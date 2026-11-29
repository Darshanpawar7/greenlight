"""What real test runners print, and every name they treat as a test file."""

import asyncio

import pytest
from test_proof import ScriptedSandbox
from test_run_flow import FIX, branch_head, make_run, origin  # noqa: F401  (origin is a fixture)

from greenlight import policy
from greenlight.sandbox import not_run_count, parse_failures
from greenlight.sandbox import TestRun as SandboxRun


@pytest.mark.parametrize("path", [
    "src/dates-test.js", "src/dates_test.ts", "src/test-dates.mjs", "src/test.js", "src/test.cts", "lib/a_test.cjs",
    "src/Dates.Test.TS", ".GIT/config", ".git", "CONFTEST.PY", ".Greenlight.toml", "Setup.py", "pkg/Tests/helpers.py",
])
def test_every_test_file_name_and_letter_case_is_protected(tmp_path, path):
    assert not policy.check_write_path(tmp_path, path).allowed, path


@pytest.mark.parametrize("path", ["src/contest.js", "src/latest.ts", "src/attest/verify.py", "src/testing.py"])
def test_names_that_only_contain_the_word_stay_writable(tmp_path, path):
    assert policy.check_write_path(tmp_path, path).allowed, path


LOGGING_FAILURE = """\
F.                                                                       [100%]
=================================== FAILURES ===================================
------------------------------ Captured log call -------------------------------
ERROR    mod:mod.py:6 bad input
=========================== short test summary info ============================
FAILED t/test_mod.py::test_a - assert 1 == 2
1 failed, 1 passed in 0.02s
"""


def test_a_logged_error_is_not_counted_as_a_failing_test():
    assert parse_failures(LOGGING_FAILURE) == (["t/test_mod.py::test_a"], 1, 1)


def test_collection_errors_are_still_read():
    out = "=== short test summary info ===\nERROR tests/test_x.py - ImportError: no\n!!! Interrupted !!!\n1 error in 0.1s\n"
    assert parse_failures(out)[0] == ["tests/test_x.py"]


@pytest.mark.parametrize("output, count", [
    ("1 passed, 2 skipped, 1 xfailed in 0.1s", 3), ("# pass 3\n# fail 0\n# skipped 2\n# todo 1\n", 3),
    ("ℹ pass 3\nℹ skipped 0\nℹ todo 0\n", 0), ("5 passed in 0.1s", 0),
])
def test_skipped_tests_are_counted(output, count):
    assert not_run_count(output) == count


class Runner(ScriptedSandbox):
    """Like ScriptedSandbox, but `behave` returns a whole result: (code, failed, passed, extra fields)."""

    async def run_tests(self, workspace, run_id, cfg, selector="", env=None):
        fixed = ">= 5" in (workspace / "src" / "calc.py").read_text()
        self.calls.append((fixed, selector))
        code, failed, passed, extra = self.behave(fixed, selector, env)
        run = SandboxRun("tests", {"CI": "true", "TZ": "UTC", **(env or {})}, code, False, "output", list(failed), passed,
                         len(failed))
        for key, value in extra.items():
            setattr(run, key, value)
        return run


def execute(tmp_path, origin, behave, base=None, **overrides):
    run, forge, _, bare = make_run(tmp_path, origin, FIX, **overrides)

    def both(fixed, selector, env):
        # the base branch is the one checkout that already says ">= 5" before the model has edited anything
        if fixed and base is not None and run.turns == 0:
            return base
        return behave(fixed, selector, env)

    run.sandbox = Runner(both)
    return run, forge, bare, asyncio.run(run.execute())


def test_skips_after_an_import_error_are_not_a_pass(tmp_path, origin):
    def behave(fixed, selector, env):
        if fixed:
            return 0, [], 1, {"not_run": 2}
        return 2, ["tests/test_calc.py"], None, {"failed_count": None}

    _, _, bare, result = execute(tmp_path, origin, behave, base=(0, [], 3, {}), max_fix_attempts=1)
    assert result.outcome == "needs_human", result.detail
    assert branch_head(bare, "feature") == origin[2]


def test_two_failures_with_one_name_must_both_fail_again(tmp_path, origin):
    calls = {"unfixed": 0}

    def behave(fixed, selector, env):
        if fixed:
            return 0, [], 5, {}
        calls["unfixed"] += 1
        both = calls["unfixed"] <= 2
        return 1, ["same name"], 3 if both else 4, {"failed_count": 2 if both else 1}

    _, _, bare, result = execute(tmp_path, origin, behave, max_fix_attempts=1)
    assert result.outcome == "needs_human", result.detail
    assert branch_head(bare, "feature") == origin[2]


def test_a_teardown_error_does_not_block_a_correct_fix(tmp_path, origin):
    def behave(fixed, selector, env):
        if fixed:
            return 0, [], 1, {}
        return 1, ["tests/test_calc.py::test_saturday"], 1, {"failed_count": None, "teardown_errors": 1}

    run, _, _, result = execute(tmp_path, origin, behave)
    assert result.outcome == "fixed", result.detail


def test_a_test_name_that_looks_like_a_path_is_not_used_as_one(tmp_path, origin):
    def behave(fixed, selector, env):
        assert "N/A" not in selector
        return (0, [], 3, {}) if fixed else (1, ["N/A is never shown", "badge"], 2, {"failed_count": 1})

    run, _, _, result = execute(tmp_path, origin, behave)
    assert result.outcome == "fixed", result.detail
    assert run.proof["failing_fixed"] == 1


def test_a_red_build_without_test_names_is_not_called_unreproduced(tmp_path, origin):
    def behave(fixed, selector, env):
        return (0, [], 3, {}) if fixed else (1, [], 3, {})

    _, forge, bare, result = execute(tmp_path, origin, behave)
    assert result.outcome == "fix_suggested" and branch_head(bare, "feature") == origin[2]
    review = next(c for c in forge.calls if c[0] == "review")
    assert "could not tell which tests failed" in review[1] and "could not reproduce" not in review[1]
