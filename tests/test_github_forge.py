"""GitHub support: request shapes, rate limits, and the safeguards around it.

Nothing here touches the network: every call goes through httpx.MockTransport.
"""

import json
import re
import time

import httpx
import pytest

from greenlight import forge as forge_mod
from greenlight import gitops, policy
from greenlight.config import ConfigError, Settings, load_settings
from greenlight.control import Bus, KillSwitch
from greenlight.forge import ForgeError, Gitea, GitHub, PullRequest, make_forge
from greenlight.runner import StateStore
from greenlight.service import Service

GH_DIFF = "diff --git a/a.py b/a.py\n--- a/a.py\n+++ b/a.py\n@@ -1 +1 @@\n-x\n+y\n"
PULL_JSON = {
    "number": 7, "title": "T", "body": None, "state": "open", "html_url": "https://github.com/Acme/Shiptime/pull/7",
    "user": {"login": "alice"},
    "head": {"ref": "feature", "sha": "h" * 40, "repo": {"full_name": "Acme/Shiptime"}},
    "base": {"ref": "main", "sha": "b" * 40, "repo": {"full_name": "Acme/Shiptime"}},
}


def make_github(handler, token="tok-123"):
    """A GitHub client wired to `handler(request) -> httpx.Response`; returns (client, seen requests)."""
    seen = []

    def wrapper(request):
        seen.append(request)
        return handler(request)

    return GitHub("https://api.github.com", token, transport=httpx.MockTransport(wrapper)), seen


def ok_json(data):
    return httpx.Response(200, json=data)


@pytest.fixture
def sleeps(monkeypatch):
    """Replace the forge's sleep so tests never wait; the list shows what it was asked to wait."""
    asked = []

    async def fake(seconds):
        asked.append(seconds)

    monkeypatch.setattr(forge_mod, "_sleep", fake)
    return asked


# ------------------------------------------------------------------ requests
async def test_headers_identify_the_client_and_carry_the_token():
    gh, seen = make_github(lambda r: ok_json({"login": "bot"}), token="tok-123")
    assert await gh.whoami() == "bot"
    h = seen[0].headers
    assert seen[0].url == "https://api.github.com/user"
    assert h["authorization"] == "Bearer tok-123"
    assert h["accept"] == "application/vnd.github+json"
    assert h["x-github-api-version"] == "2022-11-28"
    assert h["user-agent"] == "greenlight-agent"
    await gh.aclose()


async def test_no_authorization_header_without_a_token():
    gh, seen = make_github(lambda r: ok_json({"full_name": "o/r"}), token="")
    await gh.repo("o/r")
    assert "authorization" not in seen[0].headers
    await gh.aclose()


async def test_pull_diff_asks_for_the_diff_media_type_on_the_pull_url():
    gh, seen = make_github(lambda r: httpx.Response(200, text=GH_DIFF, headers={"content-type": "application/vnd.github.diff; charset=utf-8"}))
    assert await gh.pull_diff("o/r", 7) == GH_DIFF
    assert seen[0].url.path == "/repos/o/r/pulls/7"
    assert seen[0].headers["accept"] == "application/vnd.github.diff"
    await gh.aclose()


async def test_pull_diff_stays_text_even_if_the_server_labels_it_json():
    gh, _ = make_github(lambda r: httpx.Response(200, text=GH_DIFF, headers={"content-type": "application/json"}))
    assert await gh.pull_diff("o/r", 7) == GH_DIFF
    await gh.aclose()


async def test_commit_uses_the_commits_path_and_keeps_the_commit_wrapper():
    body = {"sha": "abc", "commit": {"message": "m", "author": {"email": "a@b.c"}}}
    gh, seen = make_github(lambda r: ok_json(body))
    assert (await gh.commit("o/r", "abc"))["commit"]["message"] == "m"
    assert seen[0].url.path == "/repos/o/r/commits/abc"
    assert seen[0].headers["accept"] == "application/vnd.github+json"
    await gh.aclose()


async def test_commit_diff_is_the_same_url_with_the_diff_media_type():
    gh, seen = make_github(lambda r: httpx.Response(200, text=GH_DIFF, headers={"content-type": "text/plain"}))
    assert await gh.commit_diff("o/r", "abc") == GH_DIFF
    assert seen[0].url.path == "/repos/o/r/commits/abc"
    assert seen[0].headers["accept"] == "application/vnd.github.diff"
    await gh.aclose()


async def test_lists_use_per_page_not_limit():
    gh, seen = make_github(lambda r: ok_json([]))
    await gh.open_pulls("o/r")
    await gh.comments("o/r", 7)
    assert seen[0].url.params["per_page"] == "50" and "limit" not in seen[0].url.params
    assert seen[0].url.params["state"] == "open"
    assert seen[1].url.path == "/repos/o/r/issues/7/comments" and seen[1].url.params["per_page"] == "100"
    await gh.aclose()


async def test_review_sends_line_and_side_and_only_ever_comments():
    gh, seen = make_github(lambda r: ok_json({"id": 1}))
    await gh.review("o/r", 7, "summary", [{"path": "a.py", "line": 12, "body": "hm"}], "c" * 40)
    sent = json.loads(seen[0].content)
    assert seen[0].method == "POST" and seen[0].url.path == "/repos/o/r/pulls/7/reviews"
    assert sent["event"] == "COMMENT" and sent["commit_id"] == "c" * 40 and sent["body"] == "summary"
    assert sent["comments"] == [{"path": "a.py", "body": "hm", "line": 12, "side": "RIGHT"}]
    assert "new_position" not in json.dumps(sent)
    await gh.aclose()


async def test_status_warning_becomes_failure_and_other_states_pass_through():
    gh, seen = make_github(lambda r: ok_json({}))
    await gh.status("o/r", "s" * 40, "warning", "needs a look", "http://localhost:8700/#run=1")
    await gh.status("o/r", "s" * 40, "success", "ok")
    first, second = (json.loads(r.content) for r in seen)
    assert seen[0].url.path == f"/repos/o/r/statuses/{'s' * 40}"
    assert first["state"] == "failure" and first["context"] == "greenlight" and first["target_url"].startswith("http://localhost")
    assert second["state"] == "success" and "target_url" not in second
    await gh.aclose()


async def test_no_public_method_can_merge_approve_close_or_delete():
    names = [n for n in dir(GitHub) if not n.startswith("_") and n != "aclose"]  # aclose only closes the HTTP client
    assert names, "expected the client's calls to be listed"
    assert [n for n in names if re.search(r"merge|approve|close|delete", n, re.I)] == []


# ------------------------------------------------------------------ pull request JSON
def test_pull_request_reads_githubs_json():
    pr = PullRequest.from_api("Acme/Shiptime", PULL_JSON)
    assert (pr.number, pr.author, pr.head_ref, pr.base_ref, pr.state) == (7, "alice", "feature", "main", "open")
    assert pr.head_sha == "h" * 40 and pr.base_sha == "b" * 40 and pr.body == ""
    assert pr.head_repo == "Acme/Shiptime" and pr.html_url.endswith("/pull/7")


def test_a_deleted_fork_is_not_taken_for_this_repository():
    d = {**PULL_JSON, "head": {**PULL_JSON["head"], "repo": None}}
    assert PullRequest.from_api("Acme/Shiptime", d).head_repo == ""


def test_a_pull_without_head_repo_info_falls_back_to_the_repository():
    d = {**PULL_JSON, "head": {"ref": "f", "sha": "h"}}
    assert PullRequest.from_api("o/r", d).head_repo == "o/r"


# ------------------------------------------------------------------ retries and rate limits
async def test_a_rate_limited_403_raises_at_once_with_no_retry(sleeps):
    reset = str(int(time.time()) + 3000)
    gh, seen = make_github(lambda r: httpx.Response(403, json={"message": "API rate limit exceeded"},
                                                    headers={"x-ratelimit-remaining": "0", "x-ratelimit-reset": reset}))
    with pytest.raises(ForgeError, match="GitHub rate limit"):
        await gh.pull("o/r", 7)
    assert len(seen) == 1 and sleeps == []
    await gh.aclose()


async def test_a_short_rate_limit_waits_once_then_succeeds(sleeps):
    reset = str(int(time.time()) + 5)
    answers = iter([httpx.Response(403, headers={"x-ratelimit-remaining": "0", "x-ratelimit-reset": reset}), ok_json({"login": "bot"})])
    gh, seen = make_github(lambda r: next(answers))
    assert await gh.whoami() == "bot"
    assert len(seen) == 2 and len(sleeps) == 1 and 0 < sleeps[0] < 10
    await gh.aclose()


async def test_retry_after_is_honoured_once_then_gives_up(sleeps):
    gh, seen = make_github(lambda r: httpx.Response(429, headers={"retry-after": "2"}))
    with pytest.raises(ForgeError, match="rate limit"):
        await gh.whoami()
    assert len(seen) == 2 and sleeps == [3.0]
    await gh.aclose()


async def test_a_secondary_rate_limit_message_is_recognised(sleeps):
    gh, seen = make_github(lambda r: httpx.Response(403, json={"message": "You have exceeded a secondary rate limit."}))
    with pytest.raises(ForgeError, match="rate limit"):
        await gh.whoami()
    assert len(seen) == 1 and sleeps == []
    await gh.aclose()


async def test_an_ordinary_403_is_an_error_not_a_rate_limit(sleeps):
    gh, seen = make_github(lambda r: httpx.Response(403, json={"message": "Resource not accessible by personal access token"}))
    with pytest.raises(ForgeError, match="HTTP 403") as e:
        await gh.whoami()
    assert "rate limit" not in str(e.value).lower() and len(seen) == 1 and sleeps == []
    await gh.aclose()


async def test_server_errors_are_retried_with_a_growing_pause(sleeps):
    answers = iter([httpx.Response(502), httpx.Response(503), ok_json({"login": "bot"})])
    gh, seen = make_github(lambda r: next(answers))
    assert await gh.whoami() == "bot"
    assert len(seen) == 3 and sleeps == [0.5, 1.0]
    await gh.aclose()


async def test_persistent_server_errors_stop_after_three_tries(sleeps):
    gh, seen = make_github(lambda r: httpx.Response(500))
    with pytest.raises(ForgeError, match="after retries"):
        await gh.whoami()
    assert len(seen) == 3
    await gh.aclose()


async def test_network_errors_are_retried_then_reported(sleeps):
    def boom(request):
        raise httpx.ConnectError("no route")

    gh, seen = make_github(boom)
    with pytest.raises(ForgeError, match="after retries"):
        await gh.whoami()
    assert len(seen) == 3 and sleeps == [0.5, 1.0]
    await gh.aclose()


# ------------------------------------------------------------------ settings
def test_github_mode_clones_from_the_web_address():
    s = Settings(forge="github")
    assert s.git_base_url == "https://github.com"
    assert s.public_url == "https://github.com"
    assert s.forge_hosts == frozenset({"github.com", "api.github.com"})
    assert "localhost" not in s.forge_hosts


def test_gitea_stays_the_default_and_keeps_its_addresses():
    s = Settings(gitea_url="http://localhost:3000", gitea_public_url="http://gitea.local:3000")
    assert s.forge == "gitea"
    assert s.git_base_url == "http://localhost:3000"
    assert s.forge_hosts == frozenset({"localhost", "gitea.local"})


def test_github_token_is_not_shown_when_settings_are_printed():
    assert "tok-secret-1" not in repr(Settings(forge="github", github_token="tok-secret-1"))


def test_load_settings_reads_the_github_variables(monkeypatch, tmp_path):
    for name, value in {"GREENLIGHT_FORGE": "GitHub", "GREENLIGHT_GITHUB_TOKEN": "tok-1", "GREENLIGHT_BOT_USER": "darsh",
                        "GREENLIGHT_GITHUB_API_URL": "https://ghe.example.com/api/v3/", "GREENLIGHT_GITHUB_URL": "https://ghe.example.com/"}.items():
        monkeypatch.setenv(name, value)
    s = load_settings(tmp_path / "no-such.env")
    assert (s.forge, s.github_token, s.bot_username) == ("github", "tok-1", "darsh")
    assert s.github_api_url == "https://ghe.example.com/api/v3" and s.git_base_url == "https://ghe.example.com"
    assert s.forge_hosts == frozenset({"ghe.example.com"})


def test_load_settings_defaults_to_gitea_and_rejects_unknown_forges(monkeypatch, tmp_path):
    monkeypatch.delenv("GREENLIGHT_FORGE", raising=False)
    assert load_settings(tmp_path / "no-such.env").forge == "gitea"
    monkeypatch.setenv("GREENLIGHT_FORGE", "gitlab")
    with pytest.raises(ConfigError, match="GREENLIGHT_FORGE must be one of gitea, github"):
        load_settings(tmp_path / "no-such.env")


def test_make_forge_picks_the_client_for_the_forge():
    assert type(make_forge(Settings(), "t")) is Gitea
    gh = make_forge(Settings(forge="github"), "t")
    assert type(gh) is GitHub and gh.base_url == "https://api.github.com"


# ------------------------------------------------------------------ service
def _service(tmp_path, forge, bot_user="greenlight-bot", **kw):
    s = Settings(state_dir=tmp_path / "state", traces_dir=tmp_path / "traces", work_dir=tmp_path / "work", bot_username=bot_user, **kw)
    return Service(s, Bus(), KillSwitch(s.state_dir), StateStore(s.state_dir / "runs.json"), forge, "tok", None)


class CommitForge:
    def __init__(self, email):
        self.email = email

    async def commit(self, repo, sha):
        return {"commit": {"author": {"email": self.email}}}


async def test_own_commits_are_recognised_by_the_greenlight_address_not_the_account_name(tmp_path):
    svc = _service(tmp_path, CommitForge(gitops.BOT_EMAIL), bot_user="darsh")
    assert await svc._is_own_commit("o/r", "abc") is True


async def test_the_token_owners_own_commits_are_still_reviewed(tmp_path):
    svc = _service(tmp_path, CommitForge("darsh@example.com"), bot_user="darsh")
    assert await svc._is_own_commit("o/r", "abc") is False


async def test_an_unreadable_commit_is_not_taken_for_ours(tmp_path):
    class Broken:
        async def commit(self, repo, sha):
            raise ForgeError("HTTP 404")

    assert await _service(tmp_path, Broken())._is_own_commit("o/r", "abc") is False


def test_service_create_in_github_mode_needs_a_token(tmp_path):
    s = Settings(forge="github", state_dir=tmp_path / "state", traces_dir=tmp_path / "traces", work_dir=tmp_path / "work")
    with pytest.raises(RuntimeError, match="GREENLIGHT_GITHUB_TOKEN"):
        Service.create(s)
    svc = Service.create(Settings(forge="github", github_token="tok", state_dir=tmp_path / "state",
                                  traces_dir=tmp_path / "traces", work_dir=tmp_path / "work"))
    assert type(svc.forge) is GitHub and svc.bot_token == "tok"
    assert svc.snapshot()["gitea"] == "https://github.com"


# ------------------------------------------------------------------ git
def test_git_never_falls_back_to_a_stored_credential_helper(tmp_path):
    for repo in (gitops.Repo(tmp_path), gitops.Repo(tmp_path, "darsh", "tok")):
        args = repo._args("status")
        assert "credential.helper=" in args and args[args.index("credential.helper=") - 1] == "-c"
        assert args[-1] == "status"


async def test_git_runs_with_credential_prompts_switched_off(tmp_path, monkeypatch):
    seen = {}

    async def fake_run(args, cwd=None, env=None, timeout=0):
        seen["env"] = env
        return gitops.ProcResult(0, "")

    monkeypatch.setattr(gitops, "run", fake_run)
    await gitops.Repo(tmp_path, "darsh", "tok").git("status")
    assert seen["env"]["GCM_INTERACTIVE"] == "never" and seen["env"]["GIT_TERMINAL_PROMPT"] == "0"
    assert not any("tok" == v for v in seen["env"].values())


def test_the_commit_identity_is_one_constant():
    assert gitops.BOT_EMAIL == "greenlight-bot@greenlight.test" and gitops.BOT_NAME == "greenlight-bot"


def test_fine_grained_github_tokens_are_treated_as_secrets():
    token = "github_pat_" + "A1b2C3d4E5" * 4
    assert policy.SECRET_VALUE_RE.search(f"+TOKEN_FILE = '{token}'")
    assert token not in policy.OutboundFilter(allowed_hosts=set()).redact(f"see {token}")


# ------------------------------------------------------------------ Gitea still works as before
def make_gitea(handler):
    seen = []

    def wrapper(request):
        seen.append(request)
        return handler(request)

    return Gitea("http://localhost:3000", "gt", transport=httpx.MockTransport(wrapper)), seen


async def test_gitea_review_still_uses_new_position():
    gt, seen = make_gitea(lambda r: ok_json({}))
    await gt.review("o/r", 3, "b", [{"path": "a.py", "line": 4, "body": "x"}], "c1")
    sent = json.loads(seen[0].content)
    assert seen[0].url.path == "/api/v1/repos/o/r/pulls/3/reviews"
    assert sent["comments"] == [{"path": "a.py", "body": "x", "new_position": 4}]
    assert seen[0].headers["authorization"] == "token gt"
    await gt.aclose()


async def test_gitea_status_still_allows_warning():
    gt, seen = make_gitea(lambda r: ok_json({}))
    await gt.status("o/r", "sha1", "warning", "d")
    assert json.loads(seen[0].content)["state"] == "warning"
    await gt.aclose()


async def test_gitea_keeps_its_own_urls():
    gt, seen = make_gitea(lambda r: httpx.Response(200, text="d", headers={"content-type": "text/plain"}) if r.url.path.endswith(".diff") else ok_json([]))
    await gt.pull_diff("o/r", 3)
    await gt.commit_diff("o/r", "abc")
    await gt.open_pulls("o/r")
    assert [r.url.path for r in seen[:2]] == ["/api/v1/repos/o/r/pulls/3.diff", "/api/v1/repos/o/r/git/commits/abc.diff"]
    assert seen[2].url.params["limit"] == "50"
    await gt.aclose()
