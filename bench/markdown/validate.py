"""Validate the Python-Markdown replay cases in the sandbox image.

Copy of bench/cve-bin-tool/validate.py with two changes: the default image, and the git archive
pipe is drained before waiting for git (the original can hang on Windows, see extract()).

Each check runs the case's test command the way greenlight/sandbox.py does:
the code is tarred (uid 1000, no .git/__pycache__/symlinks) and copied into a
fresh container with `docker cp`, which then runs with no network, no
capabilities, uid 1000, 1 GB memory, 1.5 CPUs and 256 processes.

  python validate.py check cases/pr-6171 [...] --clone PATH --scratch DIR [--full] [--update]
  python validate.py run SHA --cmd "python -m pytest ..." [--patch FILE] [--prune DIR ...] --clone PATH --scratch DIR

`check` builds two trees with `git archive` (line endings exactly as upstream):
  (a) parent_sha + tests.diff  -> the command must exit non-zero and every
      id in failing_before must fail;
  (b) fix_sha                  -> the command must exit 0.
It also checks that tests.diff + fix.diff on parent_sha gives fix_sha's files.
--update writes the observed failures and the fix-tree runtime into case.json.

The trees on disk leave out the case's workspace_prune folders (hundreds of MB of fixtures
that are slow to write on Windows). With --full those folders are streamed from git archive
straight into the container as well, so the tests see the complete upstream tree.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import subprocess
import sys
import tarfile
import time
import uuid
from pathlib import Path

IMAGE = "greenlight-sandbox-markdown:1"
TIMEOUT_S = 180  # greenlight Sandbox default
SKIP_DIRS = {".git", "node_modules", "__pycache__", ".pytest_cache", ".venv", "venv"}
PYTEST_FAILED = re.compile(r"^(?:FAILED|ERROR)\s+(\S+)", re.M)


def sh(args: list[str], **kw) -> subprocess.CompletedProcess:
    return subprocess.run(args, capture_output=True, **kw)


def _pruned(name: str, prune: list[str]) -> bool:
    return any(name == p or name.startswith(p.rstrip("/") + "/") for p in prune)


def extract(clone: Path, sha: str, dest: Path, prune: list[str] | None = None) -> None:
    """git archive SHA into DEST, with LF endings, without symlinks or PRUNE paths."""
    if dest.exists():
        shutil.rmtree(dest)
    dest.mkdir(parents=True)
    spec = ["--", ".", *[f":(exclude){p}" for p in prune]] if prune else []
    proc = subprocess.Popen(["git", "-C", str(clone), "-c", "core.autocrlf=false", "archive", sha, *spec],
                            stdout=subprocess.PIPE)
    with tarfile.open(fileobj=proc.stdout, mode="r|") as tar:
        for member in tar:
            if (member.isfile() or member.isdir()) and not _pruned(member.name, prune or []):
                tar.extract(member, dest, filter="data")
    # Drain the tar padding after the last member. Without this, git blocks writing
    # it into a full pipe and proc.wait() hangs forever (seen on Windows for parent
    # commits whose padding is bigger than the pipe buffer).
    proc.stdout.read()
    if proc.wait() != 0:
        raise RuntimeError(f"git archive {sha} failed")


def apply_patch(tree: Path, patch: Path) -> None:
    env = {**os.environ, "GIT_CEILING_DIRECTORIES": str(tree.parent)}
    res = sh(["git", "-c", "core.autocrlf=false", "apply", "--whitespace=nowarn", str(patch.resolve())],
             cwd=tree, env=env)
    if res.returncode != 0:
        raise RuntimeError(f"git apply {patch} failed: {res.stderr.decode(errors='replace')}")


def _add_tree(tar: tarfile.TarFile, workspace: Path) -> None:
    """Same walk and ownership as greenlight.sandbox._tar_workspace."""
    for path in sorted(workspace.rglob("*")):
        rel = path.relative_to(workspace)
        if any(part in SKIP_DIRS for part in rel.parts) or path.is_symlink():
            continue
        info = tar.gettarinfo(str(path), arcname=rel.as_posix())
        info.uid = info.gid = 1000
        info.uname = info.gname = "sandbox"
        if path.is_file():
            with path.open("rb") as fh:
                tar.addfile(info, fh)
        elif path.is_dir():
            tar.addfile(info)


def stream_paths(clone: Path, sha: str, paths: list[str]):
    """Return a copy step that streams PATHS of SHA from git archive straight into the
    container (uid 1000, no symlinks), so big folders never have to be written to disk."""

    def copy(name: str) -> None:
        git = subprocess.Popen(["git", "-C", str(clone), "-c", "core.autocrlf=false", "archive", sha,
                                "--", *paths], stdout=subprocess.PIPE)
        cp = subprocess.Popen(["docker", "cp", "-", f"{name}:/work"], stdin=subprocess.PIPE,
                              stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
        with tarfile.open(fileobj=git.stdout, mode="r|") as src, \
                tarfile.open(fileobj=cp.stdin, mode="w|") as dst:
            for member in src:
                if not (member.isfile() or member.isdir()):
                    continue
                member.uid = member.gid = 1000
                member.uname = member.gname = "sandbox"
                dst.addfile(member, src.extractfile(member) if member.isfile() else None)
        cp.stdin.close()
        out = cp.stdout.read().decode(errors="replace")
        git.stdout.read()  # drain the tar padding so git can exit
        if git.wait() != 0 or cp.wait() != 0:
            raise RuntimeError(f"streaming {paths} from {sha} failed: {out}")

    return copy


def run_in_sandbox(workspace: Path, command: str, image: str = IMAGE, extra_copy=None) -> dict:
    name = f"gl-bench-{uuid.uuid4().hex[:10]}"
    args = ["docker", "create", "--pull", "never", "--name", name, "--network", "none",
            "--memory", "1g", "--cpus", "1.5", "--pids-limit", "256",
            "--cap-drop", "ALL", "--security-opt", "no-new-privileges",
            "--user", "1000:1000", "-w", "/work", "--label", "greenlight=bench",
            "-e", "CI=true", "-e", "TZ=UTC", image, "sh", "-c", command]
    created = sh(args)
    if created.returncode != 0:
        raise RuntimeError(f"docker create failed: {created.stderr.decode(errors='replace')}")
    try:
        t0 = time.monotonic()
        cp = subprocess.Popen(["docker", "cp", "-", f"{name}:/work"], stdin=subprocess.PIPE,
                              stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
        with tarfile.open(fileobj=cp.stdin, mode="w|") as tar:
            _add_tree(tar, workspace)
        cp.stdin.close()
        cp_out = cp.stdout.read().decode(errors="replace")
        if cp.wait() != 0:
            raise RuntimeError(f"docker cp failed: {cp_out}")
        if extra_copy:
            extra_copy(name)
        copy_s = time.monotonic() - t0
        t1 = time.monotonic()
        try:
            res = sh(["docker", "start", "-a", name], timeout=TIMEOUT_S)
            out = (res.stdout + res.stderr).decode(errors="replace")
            code, timed_out = res.returncode, False
        except subprocess.TimeoutExpired as exc:
            out = ((exc.stdout or b"") + (exc.stderr or b"")).decode(errors="replace")
            code, timed_out = -1, True
        run_s = time.monotonic() - t1
    finally:
        sh(["docker", "rm", "-f", name])
    failed = list(dict.fromkeys(PYTEST_FAILED.findall(out)))
    return {"exit": code, "timed_out": timed_out, "failed": failed, "copy_s": round(copy_s, 1),
            "run_s": round(run_s, 1), "output": out}


def _summary(out: str) -> str:
    lines = [ln for ln in out.splitlines() if ln.strip()]
    return lines[-1] if lines else ""


def same_files(a: Path, b: Path, files: list[str]) -> list[str]:
    return [f for f in files if (a / f).read_bytes() != (b / f).read_bytes()]


def check_case(case_dir: Path, clone: Path, scratch: Path, update: bool, image: str, full: bool) -> bool:
    case = json.loads((case_dir / "case.json").read_text(encoding="utf-8"))
    cmd, ok = case["test_command"], True
    prune = case.get("workspace_prune", [])
    # --full: the pruned folders are streamed into the container from git archive instead of
    # being written to disk, so the container still gets the whole tree.
    print(f"== {case['id']} ({'full tree' if full or not prune else 'pruned: ' + ', '.join(prune)}): {cmd}")

    def extra(sha: str):
        return stream_paths(clone, sha, prune) if full and prune else None

    before = scratch / f"{case_dir.name}-before"
    extract(clone, case["parent_sha"], before, prune)
    apply_patch(before, case_dir / "tests.diff")
    a = run_in_sandbox(before, cmd, image, extra(case["parent_sha"]))
    missing = [t for t in case.get("failing_before", []) if t not in a["failed"]]
    print(f"  (a) parent+tests: exit {a['exit']} in {a['run_s']} s (copy {a['copy_s']} s); "
          f"failed={a['failed']}; {_summary(a['output'])}")
    if a["exit"] == 0 or a["timed_out"] or not a["failed"] or (missing and not update):
        print(f"  (a) NOT AS EXPECTED; missing={missing}\n" + a["output"][-4000:])
        ok = False

    after = scratch / f"{case_dir.name}-after"
    extract(clone, case["fix_sha"], after, prune)
    b = run_in_sandbox(after, cmd, image, extra(case["fix_sha"]))
    print(f"  (b) fix: exit {b['exit']} in {b['run_s']} s (copy {b['copy_s']} s); {_summary(b['output'])}")
    if b["exit"] != 0 or b["timed_out"]:
        print("  (b) NOT GREEN\n" + b["output"][-4000:])
        ok = False

    apply_patch(before, case_dir / "fix.diff")
    diff = same_files(before, after, case["source_files"] + case["test_files"])
    if diff:
        print(f"  parent+tests.diff+fix.diff differs from fix_sha in {diff}")
        ok = False
    shutil.rmtree(before, ignore_errors=True)
    shutil.rmtree(after, ignore_errors=True)

    if update and ok:
        case["failing_before"] = a["failed"]
        case["seconds"] = b["run_s"]
        (case_dir / "case.json").write_text(json.dumps(case, indent=2) + "\n", encoding="utf-8", newline="\n")
    print(f"  {'VALID' if ok else 'INVALID'}")
    return ok


def main() -> int:
    ap = argparse.ArgumentParser()
    sub = ap.add_subparsers(dest="mode", required=True)
    for name in ("check", "run"):
        p = sub.add_parser(name)
        p.add_argument("--clone", type=Path, required=True)
        p.add_argument("--scratch", type=Path, required=True)
        p.add_argument("--image", default=IMAGE)
    sub.choices["check"].add_argument("cases", nargs="+", type=Path)
    sub.choices["check"].add_argument("--update", action="store_true")
    sub.choices["check"].add_argument("--full", action="store_true",
                                      help="also copy the workspace_prune folders into the container")
    sub.choices["run"].add_argument("sha")
    sub.choices["run"].add_argument("--cmd", required=True)
    sub.choices["run"].add_argument("--patch", type=Path)
    sub.choices["run"].add_argument("--prune", nargs="*", default=[])
    sub.choices["run"].add_argument("--tail", type=int, default=60)
    args = ap.parse_args()

    if args.mode == "run":
        tree = args.scratch / f"run-{args.sha[:10]}-{uuid.uuid4().hex[:6]}"
        extract(args.clone, args.sha, tree, args.prune)
        if args.patch:
            apply_patch(tree, args.patch)
        r = run_in_sandbox(tree, args.cmd, args.image)
        shutil.rmtree(tree, ignore_errors=True)
        print("\n".join(r["output"].splitlines()[-args.tail:]))
        print(f"exit={r['exit']} timed_out={r['timed_out']} run_s={r['run_s']} copy_s={r['copy_s']}")
        print("failed=" + json.dumps(r["failed"]))
        return 0
    results = [check_case(c, args.clone, args.scratch, args.update, args.image, args.full) for c in args.cases]
    print(f"{sum(results)}/{len(results)} valid")
    return 0 if all(results) else 1


if __name__ == "__main__":
    sys.exit(main())
