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

BENCH = ROOT / "bench"  # read at call time (through _bench_root), so tests can point it somewhere else
FIRST_PROJECT = "cve-bin-tool"  # listed first, and the default when no project is named


def _bench_root() -> Path:
    return BENCH


@dataclass
class Project:
    """One open-source project whose real bugs are replayed (bench/<name>/project.json)."""
    name: str
    upstream: str  # owner/repo on GitHub
    upstream_url: str
    replay_repo: str  # owner/repo in the local Gitea
    image: str
    committer: str = ""
    license: str = ""
    selection_rule: str = ""
    folder: Path = field(default_factory=Path)

    @property
    def commit_url(self) -> str:
        return self.upstream_url.removesuffix(".git") + "/commit/"


_REQUIRED = ("name", "upstream", "upstream_url", "replay_repo", "image")


def load_projects() -> list[Project]:
    """Every bench/*/project.json: cve-bin-tool first, then the others by name."""
    root = _bench_root()
    out = []
    for path in sorted(root.glob("*/project.json")) if root.is_dir() else []:
        spec = json.loads(path.read_text(encoding="utf-8"))
        missing = [k for k in _REQUIRED if not spec.get(k)]
        if missing:
            raise ValueError(f"{path}: missing {', '.join(missing)}")
        out.append(Project(name=spec["name"], upstream=spec["upstream"], upstream_url=spec["upstream_url"],
                           replay_repo=spec["replay_repo"], image=spec["image"],
                           committer=spec.get("committer") or f"{spec['name']} upstream",
                           license=spec.get("license", ""), selection_rule=spec.get("selection_rule", ""), folder=path.parent))
    return sorted(out, key=lambda p: (p.name != FIRST_PROJECT, p.name))


def get_project(name: str | None = None) -> Project:
    projects = load_projects()
    if name is None and projects:
        return projects[0]
    for p in projects:
        if p.name == name:
            return p
    known = ", ".join(p.name for p in projects) or "none found"
    raise RuntimeError(f"unknown bench project {name!r} (known: {known}; each lives in bench/<name>/project.json)")


def _as_project(project: Project | str | None) -> Project:
    return project if isinstance(project, Project) else get_project(project)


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
    project: str = ""  # the project's name
    upstream: str = ""  # owner/repo of the upstream project
    replay_repo: str = ""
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


def project_dir(project: Project | str | None = None) -> Path:
    return _as_project(project).folder


def load_cases(project: Project | str | None = None) -> list[Case]:
    project = _as_project(project)
    folder = project.folder / "cases"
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
                        folder=case_dir, project=project.name, upstream=project.upstream, replay_repo=project.replay_repo,
                        source_files=spec.get("source_files", []), test_files=spec.get("test_files", []),
                        failing_before=spec.get("failing_before", []), prune=spec.get("workspace_prune", [])))
    return out


def case_for_branch(repo: str, base_branch: str) -> Case | None:
    """The case whose replay repository and base branch these are (base branches repeat across projects)."""
    for p in load_projects():
        if p.replay_repo == repo:
            return next((c for c in load_cases(p) if c.base_branch == base_branch), None)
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
async def _upstream_clone(settings: Settings, project: Project, upstream: Path | None, log) -> Path:
    if upstream:
        return upstream
    dest = settings.state_dir / "bench" / project.name
    if not (dest / ".git").exists():
        dest.parent.mkdir(parents=True, exist_ok=True)
        log(f"Cloning {project.upstream_url} (once, about a minute)...")
        res = await run(["git", "clone", "--quiet", "--filter=blob:none", project.upstream_url, str(dest)], env=clean_env(), timeout=900)
        if not res.ok:
            raise RuntimeError(f"could not clone {project.upstream_url}: {res.out[-300:]}")
    return dest


async def _snapshot(project: Project, upstream: Path, sha: str, dest: Path) -> None:
    res = await run(["git", "-C", str(upstream), "cat-file", "-e", f"{sha}^{{commit}}"], env=clean_env(), timeout=30)
    if not res.ok:
        await run(["git", "-C", str(upstream), "fetch", "--quiet", project.upstream_url, sha], env=clean_env(), timeout=600)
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


def _config(case: Case, project: Project | None = None) -> str:
    project = project or get_project(case.project)
    return ("# Greenlight's settings for this repository (read from the base branch only).\n"
            "[tests]\n"
            f"command = {json.dumps(case.test_command)}\n"
            f"image = {json.dumps(project.image)}\n")


async def setup_replay(settings: Settings, project: Project | str | None = None, upstream: Path | None = None,
                       reset: bool = False, log=print) -> list[Case]:
    project = _as_project(project)
    replay_repo = project.replay_repo
    cases = load_cases(project)
    if not cases:
        raise RuntimeError(f"no cases in {project.folder / 'cases'}")
    data = load_sandbox(settings)
    if not data:
        raise RuntimeError("run `greenlight setup` first")
    admin_pw = data["passwords"]["gl-admin"]
    api = settings.gitea_url + "/api/v1"
    org, name = replay_repo.split("/")
    up = await _upstream_clone(settings, project, upstream, log)
    async with httpx.AsyncClient(timeout=60, auth=("gl-admin", admin_pw)) as c:
        _ok(await c.post(f"{api}/orgs", json={"username": org, "full_name": "Real-bug replays", "visibility": "public"}), 422)
        if reset:
            _ok(await c.delete(f"{api}/repos/{replay_repo}"), 404)
        if (await c.get(f"{api}/repos/{replay_repo}")).status_code != 200:
            _ok(await c.post(f"{api}/orgs/{org}/repos", json={
                "name": name, "default_branch": "main", "private": False,
                "description": f"{project.upstream} just before real bug fixes were merged; each pull request adds only the upstream regression test"}))
        for user in ("alice", "greenlight-bot"):
            _ok(await c.put(f"{api}/repos/{replay_repo}/collaborators/{user}", json={"permission": "write"}))
        branches = {b["name"] for b in (await c.get(f"{api}/repos/{replay_repo}/branches", params={"limit": 100})).json() or []}
        for i, case in enumerate(cases):
            if case.base_branch in branches and not reset:
                continue
            tmp = Path(tempfile.mkdtemp(prefix="gl-replay-"))
            try:
                work = tmp / "repo"
                await _snapshot(project, up, case.parent_sha, work)
                for rel in case.prune:
                    target = (work / rel).resolve()
                    if work.resolve() in target.parents:
                        shutil.rmtree(target, ignore_errors=True)
                (work / ".greenlight.toml").write_text(_config(case, project), encoding="utf-8", newline="\n")
                repo = Repo(work, "gl-admin", admin_pw)
                await repo.git("init", "-q", "-b", case.base_branch)
                await repo.git("config", "user.name", project.committer or f"{project.name} upstream")
                await repo.git("config", "user.email", "replay@greenlight.test")
                await repo.git("add", "-A")
                await repo.git("commit", "-q", "-m",
                               f"{project.upstream} at {case.parent_sha[:10]}, just before #{case.pr} was merged\n\n"
                               f"Upstream commit: {project.commit_url}{case.parent_sha}\n"
                               f"Plus .greenlight.toml (test command and sandbox image for the replay)."
                               + (f"\nLeft out, because these tests never read them: {', '.join(case.prune)}." if case.prune else ""))
                await repo.git("remote", "add", "origin", f"{settings.gitea_url}/{replay_repo}.git")
                refs = [f"HEAD:refs/heads/{case.base_branch}"] + (["HEAD:refs/heads/main"] if i == 0 and "main" not in branches else [])
                await repo.git("push", "-q", "origin", *refs, timeout=600)
                log(f"{case.base_branch}: {project.upstream} at {case.parent_sha[:10]} (before #{case.pr})")
            finally:
                shutil.rmtree(tmp, ignore_errors=True)
        for rule in ("main", "base/*"):
            await c.delete(f"{api}/repos/{replay_repo}/branch_protections/{rule}")
            _ok(await c.post(f"{api}/repos/{replay_repo}/branch_protections", json={
                "rule_name": rule, "enable_push": True, "enable_push_whitelist": True,
                "push_whitelist_usernames": ["gl-admin"], "block_on_outdated_branch": False}))
    img = await run(["docker", "image", "inspect", project.image, "--format", "ok"], env=clean_env(), timeout=30)
    if not img.ok:
        log(f"Building the sandbox image {project.image} with {project.name}'s dependencies (a few minutes, once)...")
        res = await run(["docker", "build", "-q", "-t", project.image, str(project.folder)], env=clean_env(), timeout=1800)
        if not res.ok:
            raise RuntimeError(f"image build failed: {res.out[-500:]}")
    log(f"{replay_repo} ready with {len(cases)} cases; base branches are protected (only gl-admin can push)")
    return cases


# ------------------------------------------------------------------ one replay
async def open_case(settings: Settings, case: Case, project: Project | str | None = None, log=print) -> int:
    project = _as_project(project or case.project or None)
    replay_repo = project.replay_repo
    data = load_sandbox(settings)
    pw = data["passwords"]["alice"]
    api = settings.gitea_url + "/api/v1"
    branch = f"bug/pr-{case.pr}-{secrets.token_hex(2)}"
    tmp = Path(tempfile.mkdtemp(prefix="gl-replay-pr-"))
    try:
        await Repo(tmp, "alice", pw).git("clone", "--quiet", "--single-branch", "--branch", case.base_branch,
                                         f"{settings.gitea_url}/{replay_repo}.git", "repo", timeout=600)
        repo = Repo(tmp / "repo", "alice", pw)
        await repo.git("config", "user.name", "Alice")
        await repo.git("config", "user.email", "alice@acme.test")
        await repo.git("checkout", "-q", "-b", branch)
        patch = tmp / "tests.diff"
        patch.write_bytes(case.tests_diff.encode("utf-8"))
        await repo.git("apply", "--whitespace=nowarn", str(patch))
        await repo.git("add", "-A")
        await repo.git("commit", "-q", "-m", f"test: add the regression test from {project.upstream}#{case.pr}")
        await repo.git("push", "-q", "origin", f"HEAD:refs/heads/{branch}", timeout=300)
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
    body = (f"Replay of a real bug from {project.upstream}. The base branch is the project exactly as it was just before "
            f"{case.pr_url or 'the upstream fix'} was merged. This branch adds only that pull request's regression test "
            f"({', '.join(case.test_files)}), so the build fails until the bug is fixed. The fix the maintainers merged "
            f"is kept aside and compared afterwards.")
    async with httpx.AsyncClient(timeout=60, auth=("alice", pw)) as c:
        r = _ok(await c.post(f"{api}/repos/{replay_repo}/pulls", json={
            "title": f"Add the regression test from {project.upstream}#{case.pr}", "body": body,
            "head": branch, "base": case.base_branch}))
        number = r.json()["number"]
    log(f"Opened {replay_repo}#{number} for {project.upstream}#{case.pr}: {case.title}")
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


def write_results(results: list[dict], project: Project | str | None = None) -> Path:
    project = _as_project(project)
    out = project.folder
    path = out / "results.json"
    old = {}
    if path.exists():
        old = {r["id"]: r for r in json.loads(path.read_text(encoding="utf-8")).get("results", [])}
    for r in results:
        old[r["id"]] = r
    order = [c.id for c in load_cases(project)]
    merged = sorted(old.values(), key=lambda r: order.index(r["id"]) if r["id"] in order else 999)
    path.write_text(json.dumps({"project": project.upstream, "results": merged}, indent=1), encoding="utf-8", newline="\n")
    (out / "RESULTS.md").write_text(render_markdown(merged, project), encoding="utf-8", newline="\n")
    return path


def render_markdown(results: list[dict], project: Project | str | None = None) -> str:
    project = _as_project(project)
    fixed = [r for r in results if r["outcome"] == "fixed"]
    lines = [f"# Real-bug replays: {project.upstream}", "",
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


async def run_bench(settings: Settings, project: Project | str | None = None, only: list[str] | None = None,
                    timeout_s: float = 1200, log=print) -> list[dict]:
    project = _as_project(project)
    cases = [c for c in load_cases(project) if not only or c.id in only or str(c.pr) in only]
    results = []
    for case in cases:
        before = time.time()
        number = await open_case(settings, case, project, log=log)
        key = f"{project.replay_repo}#{number}"
        while True:
            await asyncio.sleep(3)
            done = [r for r in _runs(settings) if r.get("pr") == key and r.get("ended", 0) >= before]
            if done:
                res = summarize(settings, case, done[-1])
                results.append(res)
                write_results([res], project)
                log(f"  #{case.pr}: {res['outcome']} in {res['seconds']:.0f} s, ${res['cost_usd']:.3f}"
                    + (f", line similarity {res['compare']['line_similarity']}" if res.get("compare") else ""))
                break
            if time.time() - before > timeout_s:
                log(f"  #{case.pr}: no finished run after {timeout_s:.0f} s. Is `greenlight watch` running with "
                    f"{project.replay_repo} in GREENLIGHT_REPOS?")
                break
    return results


def dashboard_payload() -> dict:
    """What the dashboard shows: per-project scoreboards, and each case's upstream fix for side-by-side display.

    `cases` is keyed "<replay repo>@<base branch>", because base branches (base/pr-<n>) can repeat across projects.
    """
    projects, all_cases, all_results = [], {}, []
    for p in load_projects():
        cases = {c.base_branch: {"id": c.id, "project": p.name, "upstream": p.upstream, "repo": p.replay_repo, "pr": c.pr,
                                 "title": c.title, "pr_url": c.pr_url, "fix_diff": c.fix_diff, "parent_sha": c.parent_sha[:10]}
                 for c in load_cases(p)}
        path = p.folder / "results.json"
        raw = json.loads(path.read_text(encoding="utf-8")).get("results", []) if path.exists() else []
        results = [{**{k: v for k, v in r.items() if k not in ("greenlight_diff", "upstream_diff")},
                    "project": p.name, "repo": p.replay_repo} for r in raw]
        projects.append({"name": p.name, "upstream": p.upstream, "repo": p.replay_repo, "license": p.license,
                         "selection_rule": p.selection_rule, "cases": cases, "results": results})
        all_cases.update({f"{p.replay_repo}@{base}": c for base, c in cases.items()})
        all_results += results
    return {"projects": projects, "cases": all_cases, "results": all_results}
