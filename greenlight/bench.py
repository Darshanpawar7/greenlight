"""Real-bug replays: bugs that were fixed and merged in a real open-source project, replayed through Greenlight.

For each case (bench/<project>/cases/pr-<n>/):
  - a base branch `base/pr-<n>` holds the upstream project exactly as it was just before the fix
    was merged, plus a `.greenlight.toml` naming the test command and the sandbox image;
  - a pull request adds only the upstream regression test, so its build is red;
  - Greenlight handles the pull request like any other (the watcher picks it up; nobody touches it);
  - afterwards its fix is compared with the fix the project's maintainers merged (`fix.diff`),
    which Greenlight never sees.

`greenlight bench setup` builds this in the local Gitea, `greenlight bench run` opens the pull requests
one by one and records the results in bench/<project>/results.json and RESULTS.md.
"""

from __future__ import annotations

import asyncio
import difflib
import io
import json
import secrets
import shutil
import tarfile
import tempfile
import time
from dataclasses import dataclass, field
from pathlib import Path

import httpx

from .bootstrap import _ok, load_sandbox
from .config import ROOT, Settings
from .gitops import Repo
from .proc import clean_env, run
from .trace import read_trace

BENCH = ROOT / "bench"
PROJECT = "cve-bin-tool"
UPSTREAM_URL = "https://github.com/ossf/cve-bin-tool.git"
REPLAY_REPO = "replay/cve-bin-tool"
IMAGE = "greenlight-sandbox-cvebt:1"


@dataclass
class Case:
    id: str
    pr: int
    title: str
    pr_url: str
    fix_sha: str
    parent_sha: str
    test_command: str
    folder: Path
    source_files: list[str] = field(default_factory=list)
    test_files: list[str] = field(default_factory=list)
    failing_before: list[str] = field(default_factory=list)
    prune: list[str] = field(default_factory=list)  # big folders these tests never read, left out of the snapshot

    @property
    def base_branch(self) -> str:
        return f"base/pr-{self.pr}"

    @property
    def fix_diff(self) -> str:
        return (self.folder / "fix.diff").read_text(encoding="utf-8")

    @property
    def tests_diff(self) -> str:
        return (self.folder / "tests.diff").read_text(encoding="utf-8")


def project_dir(project: str = PROJECT) -> Path:
    return BENCH / project


def load_cases(project: str = PROJECT) -> list[Case]:
    folder = project_dir(project) / "cases"
    index = folder / "index.json"
    if not index.exists():
        return []
    ids = json.loads(index.read_text(encoding="utf-8"))
    if isinstance(ids, dict):
        ids = ids.get("cases", [])
    out = []
    for cid in ids:
        cid = cid["id"] if isinstance(cid, dict) else str(cid)
        num = cid.rsplit("-", 1)[-1]
        case_dir = folder / f"pr-{num}"
        spec = json.loads((case_dir / "case.json").read_text(encoding="utf-8"))
        out.append(Case(id=spec.get("id", cid), pr=int(spec["pr"]), title=spec.get("title", ""), pr_url=spec.get("pr_url", ""),
                        fix_sha=spec["fix_sha"], parent_sha=spec["parent_sha"], test_command=spec["test_command"],
                        folder=case_dir, source_files=spec.get("source_files", []), test_files=spec.get("test_files", []),
                        failing_before=spec.get("failing_before", []), prune=spec.get("workspace_prune", [])))
    return out


def case_for_branch(base_branch: str, project: str = PROJECT) -> Case | None:
    for c in load_cases(project):
        if c.base_branch == base_branch:
            return c
    return None


# ------------------------------------------------------------------ comparing fixes
def changed_lines(diff: str) -> list[str]:
    return [l[0] + " ".join(l[1:].split()) for l in diff.splitlines()
            if l[:1] in "+-" and not l.startswith(("+++", "---")) and l[1:].strip()]


def diff_files(diff: str) -> list[str]:
    return sorted({l[6:].strip() for l in diff.splitlines() if l.startswith("+++ b/")})


def compare(greenlight_diff: str, upstream_diff: str) -> dict:
    a, b = changed_lines(greenlight_diff), changed_lines(upstream_diff)
    return {"same_files": diff_files(greenlight_diff) == diff_files(upstream_diff),
            "files": diff_files(greenlight_diff), "upstream_files": diff_files(upstream_diff),
            "line_similarity": round(difflib.SequenceMatcher(None, a, b).ratio(), 2) if a and b else 0.0,
            "lines_changed": len(a), "upstream_lines_changed": len(b)}


# ------------------------------------------------------------------ setup in the local Gitea
async def _upstream_clone(settings: Settings, upstream: Path | None, log) -> Path:
    if upstream:
        return upstream
    dest = settings.state_dir / "bench" / PROJECT
    if not (dest / ".git").exists():
        dest.parent.mkdir(parents=True, exist_ok=True)
        log(f"Cloning {UPSTREAM_URL} (once, about a minute)...")
        res = await run(["git", "clone", "--quiet", "--filter=blob:none", UPSTREAM_URL, str(dest)], env=clean_env(), timeout=900)
        if not res.ok:
            raise RuntimeError(f"could not clone {UPSTREAM_URL}: {res.out[-300:]}")
    return dest


async def _snapshot(upstream: Path, sha: str, dest: Path) -> None:
    res = await run(["git", "-C", str(upstream), "cat-file", "-e", f"{sha}^{{commit}}"], env=clean_env(), timeout=30)
    if not res.ok:
        await run(["git", "-C", str(upstream), "fetch", "--quiet", UPSTREAM_URL, sha], env=clean_env(), timeout=600)
    # autocrlf off: the snapshot must be byte-for-byte upstream, whatever this machine's git settings are
    proc = await asyncio.create_subprocess_exec("git", "-c", "core.autocrlf=false", "-c", "core.eol=lf",
                                                "-C", str(upstream), "archive", "--format=tar", sha,
                                                stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE, env=clean_env())
    out, err = await proc.communicate()
    if proc.returncode != 0:
        raise RuntimeError(f"git archive {sha[:10]} failed: {err.decode(errors='replace')[-300:]}")
    dest.mkdir(parents=True, exist_ok=True)
    with tarfile.open(fileobj=io.BytesIO(out)) as tar:
        tar.extractall(dest, filter="data")


def _config(case: Case) -> str:
    return ("# Greenlight's settings for this repository (read from the base branch only).\n"
            "[tests]\n"
            f"command = {json.dumps(case.test_command)}\n"
            f"image = {json.dumps(IMAGE)}\n")


async def setup_replay(settings: Settings, upstream: Path | None = None, reset: bool = False, log=print) -> list[Case]:
    cases = load_cases()
    if not cases:
        raise RuntimeError(f"no cases in {project_dir() / 'cases'}")
    data = load_sandbox(settings)
    if not data:
        raise RuntimeError("run `greenlight setup` first")
    admin_pw = data["passwords"]["gl-admin"]
    api = settings.gitea_url + "/api/v1"
    org, name = REPLAY_REPO.split("/")
    up = await _upstream_clone(settings, upstream, log)
    async with httpx.AsyncClient(timeout=60, auth=("gl-admin", admin_pw)) as c:
        _ok(await c.post(f"{api}/orgs", json={"username": org, "full_name": "Real-bug replays", "visibility": "public"}), 422)
        if reset:
            _ok(await c.delete(f"{api}/repos/{REPLAY_REPO}"), 404)
        if (await c.get(f"{api}/repos/{REPLAY_REPO}")).status_code != 200:
            _ok(await c.post(f"{api}/orgs/{org}/repos", json={
                "name": name, "default_branch": "main", "private": False,
                "description": "ossf/cve-bin-tool just before real bug fixes were merged; each pull request adds only the upstream regression test"}))
        for user in ("alice", "greenlight-bot"):
            _ok(await c.put(f"{api}/repos/{REPLAY_REPO}/collaborators/{user}", json={"permission": "write"}))
        branches = {b["name"] for b in (await c.get(f"{api}/repos/{REPLAY_REPO}/branches", params={"limit": 100})).json() or []}
        for i, case in enumerate(cases):
            if case.base_branch in branches and not reset:
                continue
            tmp = Path(tempfile.mkdtemp(prefix="gl-replay-"))
            try:
                work = tmp / "repo"
                await _snapshot(up, case.parent_sha, work)
                for rel in case.prune:
                    target = (work / rel).resolve()
                    if work.resolve() in target.parents:
                        shutil.rmtree(target, ignore_errors=True)
                (work / ".greenlight.toml").write_text(_config(case), encoding="utf-8", newline="\n")
                repo = Repo(work, "gl-admin", admin_pw)
                await repo.git("init", "-q", "-b", case.base_branch)
                await repo.git("config", "user.name", "cve-bin-tool upstream")
                await repo.git("config", "user.email", "replay@greenlight.test")
                await repo.git("add", "-A")
                await repo.git("commit", "-q", "-m",
                               f"ossf/cve-bin-tool at {case.parent_sha[:10]}, just before #{case.pr} was merged\n\n"
                               f"Upstream commit: https://github.com/ossf/cve-bin-tool/commit/{case.parent_sha}\n"
                               f"Plus .greenlight.toml (test command and sandbox image for the replay)."
                               + (f"\nLeft out, because these tests never read them: {', '.join(case.prune)}." if case.prune else ""))
                await repo.git("remote", "add", "origin", f"{settings.gitea_url}/{REPLAY_REPO}.git")
                refs = [f"HEAD:refs/heads/{case.base_branch}"] + (["HEAD:refs/heads/main"] if i == 0 and "main" not in branches else [])
                await repo.git("push", "-q", "origin", *refs, timeout=600)
                log(f"{case.base_branch}: ossf/cve-bin-tool at {case.parent_sha[:10]} (before #{case.pr})")
            finally:
                shutil.rmtree(tmp, ignore_errors=True)
        for rule in ("main", "base/*"):
            await c.delete(f"{api}/repos/{REPLAY_REPO}/branch_protections/{rule}")
            _ok(await c.post(f"{api}/repos/{REPLAY_REPO}/branch_protections", json={
                "rule_name": rule, "enable_push": True, "enable_push_whitelist": True,
                "push_whitelist_usernames": ["gl-admin"], "block_on_outdated_branch": False}))
    img = await run(["docker", "image", "inspect", IMAGE, "--format", "ok"], env=clean_env(), timeout=30)
    if not img.ok:
        log(f"Building the sandbox image {IMAGE} with cve-bin-tool's dependencies (a few minutes, once)...")
        res = await run(["docker", "build", "-q", "-t", IMAGE, str(project_dir())], env=clean_env(), timeout=1800)
        if not res.ok:
            raise RuntimeError(f"image build failed: {res.out[-500:]}")
    log(f"{REPLAY_REPO} ready with {len(cases)} cases; base branches are protected (only gl-admin can push)")
    return cases


# ------------------------------------------------------------------ one replay
async def open_case(settings: Settings, case: Case, log=print) -> int:
    data = load_sandbox(settings)
    pw = data["passwords"]["alice"]
    api = settings.gitea_url + "/api/v1"
    branch = f"bug/pr-{case.pr}-{secrets.token_hex(2)}"
    tmp = Path(tempfile.mkdtemp(prefix="gl-replay-pr-"))
    try:
        await Repo(tmp, "alice", pw).git("clone", "--quiet", "--single-branch", "--branch", case.base_branch,
                                         f"{settings.gitea_url}/{REPLAY_REPO}.git", "repo", timeout=600)
        repo = Repo(tmp / "repo", "alice", pw)
        await repo.git("config", "user.name", "Alice")
        await repo.git("config", "user.email", "alice@acme.test")
        await repo.git("checkout", "-q", "-b", branch)
        patch = tmp / "tests.diff"
        patch.write_bytes(case.tests_diff.encode("utf-8"))
        await repo.git("apply", "--whitespace=nowarn", str(patch))
        await repo.git("add", "-A")
        await repo.git("commit", "-q", "-m", f"test: add the regression test from ossf/cve-bin-tool#{case.pr}")
        await repo.git("push", "-q", "origin", f"HEAD:refs/heads/{branch}", timeout=300)
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
    body = (f"Replay of a real bug from ossf/cve-bin-tool. The base branch is the project exactly as it was just before "
            f"{case.pr_url or 'the upstream fix'} was merged. This branch adds only that pull request's regression test "
            f"({', '.join(case.test_files)}), so the build fails until the bug is fixed. The fix the maintainers merged "
            f"is kept aside and compared afterwards.")
    async with httpx.AsyncClient(timeout=60, auth=("alice", pw)) as c:
        r = _ok(await c.post(f"{api}/repos/{REPLAY_REPO}/pulls", json={
            "title": f"Add the regression test from ossf/cve-bin-tool#{case.pr}", "body": body,
            "head": branch, "base": case.base_branch}))
        number = r.json()["number"]
    log(f"Opened {REPLAY_REPO}#{number} for ossf/cve-bin-tool#{case.pr}: {case.title}")
    return number


def _runs(settings: Settings) -> list[dict]:
    path = settings.state_dir / "runs.json"
    try:
        return json.loads(path.read_text(encoding="utf-8")).get("runs", [])
    except (OSError, json.JSONDecodeError):
        return []


def summarize(settings: Settings, case: Case, run_summary: dict) -> dict:
    trace = settings.traces_dir / run_summary["trace"]
    records = read_trace(trace) if trace.exists() else []
    commit = next((r["data"]["payload"] for r in records if r["kind"] == "action" and r["data"].get("action") == "git_commit"), {})
    verified = next((r["data"] for r in reversed(records) if r["kind"] == "decision" and r["data"].get("decision") == "verified"), {})
    diff = commit.get("diff") or verified.get("diff", "")
    end = next((r["data"] for r in records if r["kind"] == "run.end"), {})
    return {"id": case.id, "pr": case.pr, "pr_url": case.pr_url, "title": case.title,
            "run_id": run_summary["run_id"], "replay_pr": run_summary["pr"], "outcome": run_summary["outcome"],
            "seconds": run_summary["seconds"], "cost_usd": run_summary["cost_usd"],
            "turns": sum(1 for r in records if r["kind"] == "llm.response"),
            "model": next((r["data"].get("model") for r in records if r["kind"] == "run.start"), ""),
            "proof": verified.get("proof"), "pushed_sha": end.get("pushed_sha", ""),
            "greenlight_diff": diff, "upstream_diff": case.fix_diff, "compare": compare(diff, case.fix_diff) if diff else None,
            "failing_before": case.failing_before, "ended": run_summary.get("ended")}


def write_results(results: list[dict], project: str = PROJECT) -> Path:
    out = project_dir(project)
    path = out / "results.json"
    old = {}
    if path.exists():
        old = {r["id"]: r for r in json.loads(path.read_text(encoding="utf-8")).get("results", [])}
    for r in results:
        old[r["id"]] = r
    order = [c.id for c in load_cases(project)]
    merged = sorted(old.values(), key=lambda r: order.index(r["id"]) if r["id"] in order else 999)
    path.write_text(json.dumps({"project": "ossf/cve-bin-tool", "results": merged}, indent=1), encoding="utf-8", newline="\n")
    (out / "RESULTS.md").write_text(render_markdown(merged), encoding="utf-8", newline="\n")
    return path


def render_markdown(results: list[dict]) -> str:
    fixed = [r for r in results if r["outcome"] == "fixed"]
    lines = ["# Real-bug replays: ossf/cve-bin-tool", "",
             "Each row is a bug that was fixed and merged upstream. Greenlight got the project as it was just before the fix, "
             "plus only the upstream regression test, and had to write the fix itself, unattended. "
             "Generated by `greenlight bench run`; every run's full trace is in `traces/`.", "",
             f"**{len(fixed)} of {len(results)} fixed and verified**, "
             f"${sum(r['cost_usd'] for r in results):.2f} in total.", "",
             "| Upstream fix | Outcome | Time | Cost | Model turns | Same files as upstream | Line similarity | Proof | Trace |",
             "| --- | --- | --- | --- | --- | --- | --- | --- | --- |"]
    for r in results:
        cmp_ = r.get("compare") or {}
        proof = r.get("proof") or {}
        proof_txt = (f"{proof.get('failing_fixed')} fixed, fail again without it" if proof.get("fail_without_fix") else "–")
        lines.append(f"| [#{r['pr']}]({r['pr_url']}) {r['title']} | {r['outcome']} | {r['seconds']:.0f} s | ${r['cost_usd']:.3f} | "
                     f"{r['turns']} | {'yes' if cmp_.get('same_files') else ('no' if cmp_ else '–')} | "
                     f"{cmp_.get('line_similarity', '–')} | {proof_txt} | `run-{r['run_id']}.jsonl` |")
    lines += ["", "Line similarity compares the lines Greenlight changed with the lines the upstream fix changed "
              "(0 to 1, whitespace ignored). A different fix can still be correct: the tests decide, and they ran in the sandbox.", ""]
    return "\n".join(lines)


async def run_bench(settings: Settings, only: list[str] | None = None, timeout_s: float = 1200, log=print) -> list[dict]:
    cases = [c for c in load_cases() if not only or c.id in only or str(c.pr) in only]
    results = []
    for case in cases:
        before = time.time()
        number = await open_case(settings, case, log=log)
        key = f"{REPLAY_REPO}#{number}"
        while True:
            await asyncio.sleep(3)
            done = [r for r in _runs(settings) if r.get("pr") == key and r.get("ended", 0) >= before]
            if done:
                res = summarize(settings, case, done[-1])
                results.append(res)
                write_results([res])
                log(f"  #{case.pr}: {res['outcome']} in {res['seconds']:.0f} s, ${res['cost_usd']:.3f}"
                    + (f", line similarity {res['compare']['line_similarity']}" if res.get("compare") else ""))
                break
            if time.time() - before > timeout_s:
                log(f"  #{case.pr}: no finished run after {timeout_s:.0f} s. Is `greenlight watch` running with "
                    f"{REPLAY_REPO} in GREENLIGHT_REPOS?")
                break
    return results


def dashboard_payload() -> dict:
    """What the dashboard shows: the scoreboard, and each case's upstream fix for side-by-side display."""
    cases = {c.base_branch: {"id": c.id, "pr": c.pr, "title": c.title, "pr_url": c.pr_url,
                             "fix_diff": c.fix_diff, "parent_sha": c.parent_sha[:10]} for c in load_cases()}
    path = project_dir() / "results.json"
    results = json.loads(path.read_text(encoding="utf-8")).get("results", []) if path.exists() else []
    return {"project": "ossf/cve-bin-tool", "repo": REPLAY_REPO, "cases": cases,
            "results": [{k: v for k, v in r.items() if k not in ("greenlight_diff", "upstream_diff")} for r in results]}
