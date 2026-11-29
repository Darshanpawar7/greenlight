"""Flaky-test diagnosis, end to end with a real git repository and a scripted sandbox.

Two kinds of "passes when run again" are told apart: a test that depends on another test
(fails in every full run, passes alone) and one that fails at random (fails once, then passes).
Both end as outcome `flaky`: Greenlight changes nothing and never calls the model.
"""

import asyncio
import json
import subprocess
from pathlib import Path

import pytest

from greenlight.config import Settings
from greenlight.control import Bus, KillSwitch
from greenlight.forge import PullRequest
from greenlight.gitops import Repo
from greenlight.llm import Router, ScriptedProvider
from greenlight.runner import Run, StateStore
from greenlight.sandbox import TestRun as SandboxRun

VICTIM = "tests/test_quotes.py::test_checkout_lists_the_default_couriers"


def git(*args, cwd):
    subprocess.run(["git", "-c", "core.autocrlf=false", *args], cwd=cwd, check=True, capture_output=True)


@pytest.fixture
def origin(tmp_path):
    bare, work = tmp_path / "origin.git", tmp_path / "seed"
    git("init", "-q", "--bare", "-b", "main", str(bare), cwd=tmp_path)
    work.mkdir()
    git("init", "-q", "-b", "main", cwd=work)
    git("config", "user.email", "m@acme.test", cwd=work)
    git("config", "user.name", "M", cwd=work)
    (work / "app.py").write_text("X = 1\n", newline="\n")
    (work / "tests").mkdir()
    (work / VICTIM.split("::")[0]).write_text("# the test file the failing id names\n", newline="\n")
    git("add", "-A", cwd=work)
    git("commit", "-q", "-m", "base", cwd=work)
    base = subprocess.run(["git", "rev-parse", "HEAD"], cwd=work, capture_output=True, text=True).stdout.strip()
    git("checkout", "-q", "-b", "feature", cwd=work)
    (work / "app.py").write_text("X = 2\n", newline="\n")
    git("commit", "-q", "-am", "change", cwd=work)
    head = subprocess.run(["git", "rev-parse", "HEAD"], cwd=work, capture_output=True, text=True).stdout.strip()
    git("remote", "add", "origin", str(bare), cwd=work)
    git("push", "-q", "origin", "main", "feature", cwd=work)
    return bare, base, head


class FakeForge:
    def __init__(self, pr: PullRequest):
        self.pr, self.calls = pr, []

    async def pull(self, repo, n):
        return self.pr

    async def pull_diff(self, repo, n):
        return "diff --git a/app.py b/app.py\n--- a/app.py\n+++ b/app.py\n@@ -1 +1 @@\n-X = 1\n+X = 2\n"

    async def comments(self, repo, n):
        return []

    async def issue(self, repo, n):
        return None

    async def commit(self, repo, sha):
        return {"commit": {"message": "change"}}

    async def comment(self, repo, n, body):
        self.calls.append(("comment", body))

    async def review(self, repo, n, body, comments, commit_id):
        self.calls.append(("review", body, comments))

    async def status(self, repo, sha, state, description, target_url=""):
        self.calls.append(("status", state, description))


def _red(env):
    out = f"FAILED {VICTIM} - assert False\n1 failed, 3 passed"
    return SandboxRun("pytest", {"CI": "true", "TZ": "UTC", **(env or {})}, 1, False, out, [VICTIM], 3, 1)


def _green(env):
    return SandboxRun("pytest", {"CI": "true", "TZ": "UTC", **(env or {})}, 0, False, "4 passed", [], 4, 0)


class OrderDependentSandbox:
    """The victim fails in every full run and passes when it runs alone."""
    image = "fake"

    def __init__(self):
        self.selectors = []

    async def run_tests(self, workspace, run_id, cfg, selector="", env=None):
        self.selectors.append(selector)
        return _green(env) if selector == VICTIM else _red(env)


class IntermittentSandbox:
    """The failure happens once, then every later run passes."""
    image = "fake"

    def __init__(self):
        self.selectors = []

    async def run_tests(self, workspace, run_id, cfg, selector="", env=None):
        self.selectors.append(selector)
        return _red(env) if len(self.selectors) == 1 else _green(env)


def make_run(tmp_path, origin, sandbox):
    bare, base, head = origin
    settings = Settings(state_dir=tmp_path / "state", traces_dir=tmp_path / "traces", work_dir=tmp_path / "work",
                        gitea_url="http://localhost:3000")
    pr = PullRequest("acme/x", 1, "Change", "Bump X.", "alice", "feature", head, "acme/x", "main", base, "", "open")
    forge = FakeForge(pr)
    run = Run(settings, forge, "tok", sandbox, Router([ScriptedProvider([])]), KillSwitch(settings.state_dir), Bus(),
              StateStore(settings.state_dir / "runs.json"), "acme/x", 1)

    async def prepare():
        run.repo = await Repo.clone(str(bare), run.workspace_path)
        await run.repo.checkout(head)

    run.prepare = prepare
    return run, forge, bare


def records_of(result):
    return [json.loads(line) for line in Path(result.trace_path).read_text(encoding="utf-8").splitlines()]


def head_of(bare, branch):
    return subprocess.run(["git", "rev-parse", branch], cwd=bare, capture_output=True, text=True).stdout.strip()


def diagnose_decision(records):
    return next(r["data"] for r in records if r["kind"] == "decision" and r["data"].get("decision") == "flaky")


def test_a_test_that_fails_only_after_other_tests_is_called_order_dependent(tmp_path, origin):
    sandbox = OrderDependentSandbox()
    run, forge, bare = make_run(tmp_path, origin, sandbox)
    result = asyncio.run(run.execute())
    assert result.outcome == "flaky", result.detail
    # full run, the failing test alone, then the full suite once more
    assert sandbox.selectors == ["", VICTIM, ""]
    records = records_of(result)
    assert diagnose_decision(records)["flake_kind"] == "order_dependent"
    assert not [r for r in records if r["kind"] == "llm.request"]  # the model was never asked
    assert head_of(bare, "feature") == origin[2] and head_of(bare, "main") == origin[1]  # nothing pushed
    comment = next(c[1] for c in forge.calls if c[0] == "comment")
    assert "on its own" in comment and "fixture" in comment
    assert ("status", "failure", "Test fails only after other tests (order-dependent), not a code bug") in forge.calls
    assert [c for c in forge.calls if c[0] == "status"][-1][1] == "failure"


def test_a_test_that_fails_once_and_then_passes_is_called_intermittent(tmp_path, origin):
    sandbox = IntermittentSandbox()
    run, forge, bare = make_run(tmp_path, origin, sandbox)
    result = asyncio.run(run.execute())
    assert result.outcome == "flaky", result.detail
    assert sandbox.selectors == ["", VICTIM, ""]
    records = records_of(result)
    assert diagnose_decision(records)["flake_kind"] == "intermittent"
    assert not [r for r in records if r["kind"] == "llm.request"]
    assert head_of(bare, "feature") == origin[2]
    comment = next(c[1] for c in forge.calls if c[0] == "comment")
    assert "passed when run again on the same code" in comment and "on its own" not in comment
    assert ("status", "failure", "Flaky test, not this change") in forge.calls
