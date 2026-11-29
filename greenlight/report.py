"""What Greenlight writes on the pull request: short, factual, checkable."""

from __future__ import annotations

from typing import TYPE_CHECKING

if TYPE_CHECKING:  # pragma: no cover
    from .runner import Run, VerifyResult
    from .sandbox import TestRun

DEFAULT_ENV = {"CI": "true", "TZ": "UTC"}


def _env(env: dict) -> str:
    """Only the settings that differ from the sandbox defaults."""
    return " ".join(f"{k}={v}" for k, v in (env or {}).items() if DEFAULT_ENV.get(k) != v)


LEVEL_ICON = {"high": "🔴", "medium": "🟠", "low": "⚪"}


def _footer(run: "Run") -> str:
    b = run.budget()
    model = getattr(run.router.current, "model", "")
    link = run.settings.shareable_dashboard_url
    trace = f"[live trace]({link}/#run={run.run_id})" if link else f"trace `run-{run.run_id}.jsonl`"
    return (f"\n\n<sub>Greenlight · run `{run.run_id}` · {b['seconds']} s · ${run.cost:.3f} · {model} · "
            f"{trace} · tests ran in a sandbox with no network</sub>")


def _shield(run: "Run") -> str:
    if not run.findings:
        return ""
    cats = sorted({f.category.replace("_", " ") for f in run.findings})
    where = sorted({f.source.split(":")[0].replace("pr.", "pull request ") for f in run.findings})
    return (f"\n\n**🛡️ Ignored:** {len(run.findings)} line(s) in the {', '.join(where)} were addressed to automated tools "
            f"({', '.join(cats)}). Greenlight treats them as data: it has no approve, merge or delete permission, "
            f"and nothing it posts repeats tokens or links from them.")


def _risks(risks) -> str:
    if not risks:
        return ""
    rows = "\n".join(f"| {LEVEL_ICON[r.level]} {r.level} | `{r.path}`{':' + str(r.line) if r.line else ''} | {r.message} |" for r in risks[:8])
    return f"\n\n**Risk flags** (fixed rules, not model opinion):\n\n| | Where | What |\n|---|---|---|\n{rows}"


def _tests(tr: "TestRun") -> str:
    n_fail = tr.failed_count if tr.failed_count is not None else len(tr.failed)
    names = ", ".join(f"`{f}`" for f in tr.failed[:5]) or "see the trace"
    env = f" with `{_env(tr.env)}`" if _env(tr.env) else ""
    return f"{n_fail} failing{env}: {names}"


def green_report(run: "Run", risks) -> str:
    head = "### 🟢 Greenlight: tests pass"
    if any(r.level == "high" for r in risks):
        head = "### 🟡 Greenlight: tests pass, but a person should look at this"
    passed = next((t.passed_count for t in reversed(run.test_runs) if t.green), None)
    body = f"{head}\n\nThe whole suite passes in the sandbox" + (f" ({passed} tests)." if passed else ".")
    return body + _risks(risks) + _shield(run) + _footer(run)


def diagnosis_report(run: "Run", verdict: str, head: "TestRun", risks) -> str:
    if verdict == "flaky" and run.flake_kind == "order_dependent":
        text = (f"### 🔗 Greenlight: the test depends on other tests, not this change\n\nThe build failed ({_tests(head)}). "
                "Greenlight ran that test on its own and it passed. It then ran the whole suite a second time and the "
                "same test failed again. So the test passes or fails depending on what ran before it: "
                "another test leaves some shared state behind (a registry, a global, a file) that this test does not expect. "
                "That is a problem in the tests, not in the code under review, so Greenlight did not change anything "
                "(it fixes code, not tests). The usual fix is to make the test independent: reset the shared state "
                "in a fixture, so every test starts clean. Until then it can fail whenever the test order changes "
                "or the suite is split across CI machines.")
    elif verdict == "flaky":
        text = (f"### 🔁 Greenlight: flaky test, not this change\n\nThe build failed ({_tests(head)}), "
                "but the same tests passed when run again on the same code. Greenlight did not change anything. "
                "Re-run the build; if it keeps happening, the test needs fixing.")
    else:
        text = (f"### ⏪ Greenlight: already failing on `{run.pr.base_ref}`\n\nThe build fails ({_tests(head)}), "
                f"and the same tests fail on `{run.pr.base_ref}` without this pull request. This change did not cause it, "
                "so Greenlight left it alone.")
    return text + _risks(risks) + _shield(run) + _footer(run)


def fixed_report(run: "Run", finished: dict, head: "TestRun", verified: "VerifyResult", risks, sha: str) -> str:
    proof = "\n".join(
        f"- {'✅' if r.green else '❌'} after: `{r.command}`" + (f" with `{_env(r.env)}`" if _env(r.env) else "")
        + (f": {r.passed_count} passed" if r.passed_count is not None else "")
        for r in verified.runs if r is not verified.counterfactual)
    if verified.counterfactual is not None:
        n = run.proof.get("fail_without_fix", 0)
        same = "the same test fails" if n == 1 else f"the same {n} tests fail"
        proof += f"\n- ✅ with the fix set aside: {same} again, so the change is what fixed {'it' if n == 1 else 'them'}"
    before = f"- ❌ before: {head.failed_count if head.failed_count is not None else len(head.failed)} failed" + (
        f", {head.passed_count} passed" if head.passed_count is not None else "")
    diff = (finished.get("diff") or "").strip()
    diff_block = f"\n\n<details open><summary>The change</summary>\n\n```diff\n{diff[:4000]}\n```\n</details>" if diff else ""
    return (f"### ✅ Greenlight fixed the build: commit `{sha[:10]}`\n\n"
            f"**What failed:** {_tests(head)}\n\n**Why:** {finished['root_cause']}\n\n**Fix:** {finished['summary']}"
            f"{diff_block}\n\n"
            f"**Proof** (sandbox, no network):\n{before}\n{proof}\n\n"
            f"Pushed to `{run.pr.head_ref}` as a normal commit (no force push). Revert it if you disagree."
            + _risks(risks) + _shield(run) + _footer(run))


def suggested_report(run: "Run", finished: dict, head: "TestRun", verified: "VerifyResult", risks, diff: str,
                     salvaged: bool = False) -> str:
    if not verified.proven:
        return (f"### 🧩 Greenlight has a possible fix, not proven\n\n**Why (the model's view):** {finished['root_cause']}\n\n"
                + ("Greenlight could not reproduce the failure in its sandbox" if head.green else
                   "The build failed in the sandbox, but Greenlight could not tell which tests failed")
                + ", so nothing proves this change fixes it. The suite "
                f"passes with it, but it is not pushed; a person should judge it.\n\n```diff\n{diff[:5000]}\n```"
                + _risks(risks) + _shield(run) + _footer(run))
    why = ("The model provider stopped answering before the model explained this change, so Greenlight checked it in code "
           "instead: the failing tests pass, the whole suite passes, and without the change they fail again. "
           "It is not pushed, because nobody explained it; a person should read it and apply it."
           if salvaged else "Greenlight can't push to this branch, so here is the change. The tests pass with it.")
    return (f"### 🩹 Greenlight found a verified fix\n\n**What failed:** {_tests(head)}\n\n**Why:** {finished['root_cause']}\n\n"
            f"{why}\n\n```diff\n{diff[:5000]}\n```"
            + _risks(risks) + _shield(run) + _footer(run))


def escalation_report(run: "Run", finished: dict, head: "TestRun", risks) -> str:
    title = {"needs_human": "needs a person", "not_a_code_problem": "this looks like an environment problem"}.get(
        finished["outcome"], "needs a person")
    what = _tests(head) if not head.green else "the CI report on this pull request"
    return (f"### 🙋 Greenlight: {title}\n\n**What failed:** {what}\n\n**Why:** {finished.get('root_cause') or 'unclear'}\n\n"
            f"**What a person should decide:** {finished.get('summary') or '-'}\n\n"
            "<sub>Why, and what to decide, are the model's notes, not checked by Greenlight.</sub>\n\n"
            "Greenlight changed nothing on this branch."
            + _risks(risks) + _shield(run) + _footer(run))


def commit_title(text: str) -> str:
    first = (text or "make the failing tests pass").strip().splitlines()[0].split(". ")[0].rstrip(".").replace("`", "")
    if first.lower().startswith(("fix:", "fix(")):
        return first if len(first) <= 72 else first[:69].rstrip() + "..."
    title = f"fix: {first[0].lower() + first[1:] if first else 'make the failing tests pass'}"
    return title if len(title) <= 72 else title[:69].rstrip() + "..."


def proof_line(proof: dict) -> str:
    n = proof.get("failing_fixed", 0)
    parts = [f"{n} failing test{'s now pass' if n != 1 else ' now passes'}"]
    if proof.get("suite_passed") is not None:
        parts.append(f"full suite {proof['suite_passed']} passed")
    if proof.get("fail_without_fix"):
        parts.append("they fail again without this change")
    parts.append("no test files changed")
    return "; ".join(parts)


def commit_body(finished: dict, run_id: str, proof: dict | None = None, trace_head: str = "") -> str:
    body = (f"{finished['summary']}\n\nWhy the tests failed: {finished['root_cause']}\n\n"
            f"Verified by Greenlight in a sandbox with no network and no secrets.")
    # Trailers: a receipt anyone can check with `greenlight receipt <repo> <sha>`.
    trailers = [f"Greenlight-Run: {run_id}"]
    if proof:
        trailers.append(f"Greenlight-Proof: {proof_line(proof)}")
    if trace_head:
        trailers.append(f"Greenlight-Trace-Head: {trace_head}")
    return body + "\n\n" + "\n".join(trailers)
