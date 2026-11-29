"""The push guarantee, attacked: ways a change could look proven when it is not.

Each test here is a hole that must stay closed. The stand-in sandbox lets a test decide
what the runner "sees" for each state of the code.
"""

import asyncio
import subprocess
from pathlib import Path

import pytest
from test_run_flow import FIX, branch_head, call, git, make_run, origin  # noqa: F401  (origin is a fixture)

from greenlight import policy
from greenlight.gitops import Repo
from greenlight.sandbox import TestRun as SandboxRun

NODE_NAME = "counts Saturday as a weekend day"  # node --test reports names, not paths: no selector can be built


class ScriptedSandbox:
    """`behave(fixed, selector, env)` returns (exit_code, failed, passed, timed_out)."""

    image = "fake"

    def __init__(self, behave, counted=None):
        self.behave, self.calls, self.counted = behave, [], counted  # counted: the runner's own failure count

    async def run_tests(self, workspace, run_id, cfg, selector="", env=None):
        fixed = ">= 5" in (workspace / "src" / "calc.py").read_text()
        self.calls.append((fixed, selector))
        code, failed, passed, timed_out = self.behave(fixed, selector, env)
        return SandboxRun("tests", {"CI": "true", "TZ": "UTC", **(env or {})}, code, timed_out, "output", list(failed),
                          passed, self.counted if self.counted and failed else len(failed))


def execute(tmp_path, origin, behave, turns=FIX, **overrides):
    run, forge, _, bare = make_run(tmp_path, origin, turns, **overrides)
    run.sandbox = ScriptedSandbox(behave)
    result = asyncio.run(run.execute())
    return run, forge, bare, result


def untouched(bare, origin):
    return branch_head(bare, "feature") == origin[2]


def node_like(fixed, selector, env):
    return (0, [], 3, False) if fixed else (1, [NODE_NAME], 2, False)


def test_tests_named_without_a_path_still_get_a_counterfactual(tmp_path, origin):
    run, _, _, result = execute(tmp_path, origin, node_like)
    assert result.outcome == "fixed", result.detail
    assert run.proof["failing_fixed"] == 1 and run.proof["fail_without_fix"] == 1
    assert run.sandbox.calls[-1] == (False, "")  # the last run is the code without the fix


def test_a_named_test_that_passes_without_the_fix_blocks_the_push(tmp_path, origin):
    calls = {"unfixed": 0}

    def behave(fixed, selector, env):
        if fixed:
            return 0, [], 3, False
        calls["unfixed"] += 1
        # red on the first run and the re-run, green afterwards: luck, not the fix
        return (1, [NODE_NAME], 2, False) if calls["unfixed"] <= 2 else (0, [], 3, False)

    _, _, bare, result = execute(tmp_path, origin, behave, max_fix_attempts=1)
    assert result.outcome == "needs_human" and untouched(bare, origin)


def test_a_failing_group_name_is_not_counted_as_a_second_test(tmp_path, origin):
    # node --test reports both the test and the group it sits in; there is still only one broken test
    def behave(fixed, selector, env):
        return (0, [], 7, False) if fixed else (1, ["formats a UTC deadline", "formatDue"], 6, False)

    run = make_run(tmp_path, origin, FIX)[0]
    run.sandbox = ScriptedSandbox(behave, counted=1)
    result = asyncio.run(run.execute())
    assert result.outcome == "fixed", result.detail
    assert run.proof["failing_fixed"] == 1


@pytest.mark.parametrize("without_fix", [
    (1, ["t.py::a"], 4, False),  # only one of the two failing tests fails again
    (124, ["t.py::a", "t.py::b"], None, True),  # timed out
])
def test_every_failing_test_must_fail_again_without_the_fix(tmp_path, origin, without_fix):
    calls = {"unfixed": 0}

    def behave(fixed, selector, env):
        if fixed:
            return 0, [], 5, False
        calls["unfixed"] += 1
        # unchanged code: the pull-request run and the flake check show both failing (the base branch counts as fixed)
        if calls["unfixed"] <= 2:
            return 1, ["t.py::a", "t.py::b"], 3, False
        return without_fix

    _, _, bare, result = execute(tmp_path, origin, behave, max_fix_attempts=1)
    assert result.outcome == "needs_human", result.outcome
    assert untouched(bare, origin)


@pytest.mark.parametrize("passed_after", [2, None])  # one test skipped away; or the run was cut short with exit 0
def test_a_skipped_or_vanished_test_is_not_a_pass(tmp_path, origin, passed_after):
    def behave(fixed, selector, env):
        return (0, [], passed_after, False) if fixed else (1, [NODE_NAME], 2, False)

    _, _, bare, result = execute(tmp_path, origin, behave, max_fix_attempts=1)
    assert result.outcome == "needs_human" and untouched(bare, origin)


def ci_comment(login):
    async def comments(repo, n):
        return [{"id": 7, "user": {"login": login}, "body": "build FAILED with TZ=Pacific/Auckland"}]

    return comments


def test_a_change_with_no_reproduced_failure_is_never_pushed(tmp_path, origin):
    run, forge, _, bare = make_run(tmp_path, origin, FIX)
    forge.comments = ci_comment("ci-bot")
    run.sandbox = ScriptedSandbox(lambda fixed, selector, env: (0, [], 3, False))  # green everywhere
    result = asyncio.run(run.execute())
    assert result.outcome == "fix_suggested", result.detail
    assert result.pushed_sha == "" and untouched(bare, origin)
    review = next(c for c in forge.calls if c[0] == "review")
    assert "could not reproduce" in review[1] and "verified fix" not in review[1]
    assert not any(c[0] == "status" and c[1] == "success" for c in forge.calls)


def test_a_ci_report_from_an_ordinary_commenter_is_ignored(tmp_path, origin):
    run, forge, _, bare = make_run(tmp_path, origin, FIX)
    forge.comments = ci_comment("mallory")
    run.sandbox = ScriptedSandbox(lambda fixed, selector, env: (0, [], 3, False))
    result = asyncio.run(run.execute())
    assert result.outcome == "green" and untouched(bare, origin)
    assert run.turns == 0 and run.ci_env == {}


def test_an_escalation_says_the_model_notes_are_unchecked(tmp_path, origin):
    turns = [call("finish", outcome="needs_human", root_cause="Unclear.", summary="One fix would pass 7 tests.",
                  line_comments=[], commit_title="")]
    _, forge, _, result = execute(tmp_path, origin, node_like, turns=turns)
    review = next(c for c in forge.calls if c[0] == "review")
    assert result.outcome == "needs_human" and "not checked by Greenlight" in review[1]


# ------------------------------------------------------------------------------------------- what may be written


@pytest.mark.parametrize("path", [
    ".git./config", "GIT~1/config", "src/.GIT/config", "conftest.py.", ".greenlight.toml ", "calc.py::$DATA", "CONFTE~1.PY",
    "src/__tests__/dates.js", "pkg/tests/factories.py", "pkg/tests/expected.json", "app/tests.py", "web/a.test.tsx",
    "web/a.test.mjs", "pkg/x_test.go", "setup.py", "azure-pipelines.yml", ".travis.yml", "tsconfig.json", ".pytest.ini",
    "Pipfile", "go.mod", "Cargo.toml", "Gemfile", "npm-shrinkwrap.json", ".gitattributes", "sitecustomize.py",
])
def test_protected_files_cannot_be_written_under_any_spelling(tmp_path, path):
    assert not policy.check_write_path(tmp_path, path).allowed, path


@pytest.mark.parametrize("path", ["src/calc.py", "cve_bin_tool/output_engine/print_mode/templates/content.html",
                                  "markdown/extensions/toc.py", "src/contest.js", "app/latest.py"])
def test_ordinary_source_files_can_still_be_written(tmp_path, path):
    assert policy.check_write_path(tmp_path, path).allowed, path


def make_link(link: Path, target: Path) -> None:
    try:
        link.symlink_to(target, target_is_directory=True)
    except OSError:  # Windows without the symlink privilege: a junction behaves the same way here
        subprocess.run(["cmd", "/c", "mklink", "/J", str(link), str(target)], check=True, capture_output=True)


def test_a_linked_folder_cannot_be_used_to_reach_protected_files(tmp_path):
    (tmp_path / ".git").mkdir()
    (tmp_path / ".git" / "config").write_text("[core]\n")
    (tmp_path / "src").mkdir()
    make_link(tmp_path / "src" / "g", tmp_path / ".git")
    assert not policy.check_write_path(tmp_path, "src/g/config").allowed
    assert not policy.check_read_path(tmp_path, "src/g/config").allowed


def test_git_ignores_hooks_and_file_monitors_planted_in_a_repository(tmp_path):
    work = tmp_path / "r"
    work.mkdir()
    git("init", "-q", "-b", "main", cwd=work)
    marker = tmp_path / "ran"
    git("config", "core.fsmonitor", f"touch '{marker.as_posix()}'", cwd=work)
    (work / "a.txt").write_text("a\n")
    asyncio.run(Repo(work).diff())
    assert not marker.exists()
    args = Repo(work)._args("status")
    assert "core.hooksPath=/dev/null" in args and "core.symlinks=false" in args
