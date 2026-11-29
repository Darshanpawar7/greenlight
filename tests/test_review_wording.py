"""What a person reads on the pull request must not look like a failure when it is the proof."""

import asyncio

from test_run_flow import FIX, make_run, origin  # noqa: F401  (origin is a fixture)


def review_and_statuses(tmp_path, origin, **overrides):
    run, forge, _, _ = make_run(tmp_path, origin, FIX, **overrides)
    seen = []
    original = forge.status

    async def status(repo, sha, state, description, target_url=""):
        seen.append(target_url)
        await original(repo, sha, state, description, target_url)

    forge.status = status
    result = asyncio.run(run.execute())
    assert result.outcome == "fixed", result.detail
    return next(c for c in forge.calls if c[0] == "review")[1], seen


def test_the_check_without_the_fix_reads_as_proof_not_as_a_failure(tmp_path, origin):
    review, _ = review_and_statuses(tmp_path, origin)
    proof = review[review.index("**Proof**"):review.index("Pushed to")]
    assert "with the fix set aside: the same test fails again" in proof
    assert "❌ after" not in proof and proof.count("❌") == 1  # only the "before" line


def test_a_local_dashboard_link_is_not_posted_to_github(tmp_path, origin):
    review, urls = review_and_statuses(tmp_path, origin, forge="github")
    assert "localhost" not in review and "trace `run-" in review
    assert urls and all(u == "" for u in urls)


def test_the_local_forge_keeps_its_live_links(tmp_path, origin):
    review, urls = review_and_statuses(tmp_path, origin)
    assert "[live trace](http://localhost:" in review
    assert all(u.startswith("http://localhost:") for u in urls)
