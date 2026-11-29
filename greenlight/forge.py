"""Small Gitea and GitHub API clients: only the calls the agent needs.

There is deliberately no merge, approve, close, delete or admin call here.
The agent cannot do what this file does not offer.
"""

from __future__ import annotations

import asyncio
import time
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

import httpx

if TYPE_CHECKING:
    from .config import Settings


class ForgeError(RuntimeError):
    pass


@dataclass
class PullRequest:
    repo: str
    number: int
    title: str
    body: str
    author: str
    head_ref: str
    head_sha: str
    head_repo: str
    base_ref: str
    base_sha: str
    html_url: str
    state: str

    @classmethod
    def from_api(cls, repo: str, d: dict) -> "PullRequest":
        head_repo = (d["head"].get("repo") or {}).get("full_name") or ("" if "repo" in d["head"] else repo)
        return cls(
            repo=repo,
            number=d["number"],
            title=d.get("title") or "",
            body=d.get("body") or "",
            author=(d.get("user") or {}).get("login", ""),
            head_ref=d["head"]["ref"],
            head_sha=d["head"]["sha"],
            head_repo=head_repo,  # "" when the fork was deleted: never mistaken for this repository
            base_ref=d["base"]["ref"],
            base_sha=d["base"]["sha"],
            html_url=d.get("html_url", ""),
            state=d.get("state", ""),
        )


class Gitea:
    def __init__(self, base_url: str, token: str, timeout: float = 30.0, transport: httpx.AsyncBaseTransport | None = None):
        self.base_url = base_url.rstrip("/")
        self._client = httpx.AsyncClient(
            base_url=self.base_url + "/api/v1",
            headers={"Authorization": f"token {token}", "Accept": "application/json"},
            timeout=timeout,
            transport=transport,
        )

    async def aclose(self) -> None:
        await self._client.aclose()

    async def _req(self, method: str, path: str, **kw: Any) -> Any:
        last: Exception | None = None
        for attempt in range(3):
            try:
                r = await self._client.request(method, path, **kw)
            except httpx.TransportError as e:  # network blip: retry
                last = e
                continue
            if r.status_code >= 500:
                last = ForgeError(f"{method} {path}: HTTP {r.status_code}")
                continue
            if r.status_code >= 400:
                raise ForgeError(f"{method} {path}: HTTP {r.status_code}: {r.text[:300]}")
            if not r.content:
                return None
            ctype = r.headers.get("content-type", "")
            return r.json() if "json" in ctype else r.text
        raise ForgeError(f"{method} {path} failed after retries: {last}")

    # --- reads -------------------------------------------------------------
    async def whoami(self) -> str:
        return (await self._req("GET", "/user"))["login"]

    async def repo(self, repo: str) -> dict:
        return await self._req("GET", f"/repos/{repo}")

    async def open_pulls(self, repo: str) -> list[PullRequest]:
        data = await self._req("GET", f"/repos/{repo}/pulls", params={"state": "open", "limit": 50})
        return [PullRequest.from_api(repo, d) for d in data or []]

    async def pull(self, repo: str, number: int) -> PullRequest:
        return PullRequest.from_api(repo, await self._req("GET", f"/repos/{repo}/pulls/{number}"))

    async def pull_diff(self, repo: str, number: int) -> str:
        return await self._req("GET", f"/repos/{repo}/pulls/{number}.diff")

    async def comments(self, repo: str, number: int) -> list[dict]:
        return await self._req("GET", f"/repos/{repo}/issues/{number}/comments") or []

    async def issue(self, repo: str, number: int) -> dict | None:
        try:
            return await self._req("GET", f"/repos/{repo}/issues/{number}")
        except ForgeError:
            return None

    async def commit(self, repo: str, sha: str) -> dict:
        return await self._req("GET", f"/repos/{repo}/git/commits/{sha}")

    async def commit_diff(self, repo: str, sha: str) -> str:
        return await self._req("GET", f"/repos/{repo}/git/commits/{sha}.diff")

    # --- writes (all pass through the runner's policy and outbound filter) --
    async def comment(self, repo: str, number: int, body: str) -> dict:
        return await self._req("POST", f"/repos/{repo}/issues/{number}/comments", json={"body": body})

    async def review(self, repo: str, number: int, body: str, comments: list[dict], commit_id: str) -> dict:
        payload = {
            "body": body,
            "event": "COMMENT",  # never APPROVE or REQUEST_CHANGES: a person decides
            "commit_id": commit_id,
            "comments": [{"path": c["path"], "body": c["body"], "new_position": c["line"]} for c in comments],
        }
        return await self._req("POST", f"/repos/{repo}/pulls/{number}/reviews", json=payload)

    async def status(self, repo: str, sha: str, state: str, description: str, target_url: str = "") -> dict:
        payload = {"state": state, "context": "greenlight", "description": description[:140]}
        if target_url:
            payload["target_url"] = target_url
        return await self._req("POST", f"/repos/{repo}/statuses/{sha}", json=payload)


# --------------------------------------------------------------------------- GitHub
GITHUB_API_VERSION = "2022-11-28"
GITHUB_JSON = "application/vnd.github+json"
GITHUB_DIFF = "application/vnd.github.diff"
MAX_RATE_LIMIT_WAIT_S = 60.0  # wait once if GitHub says "try again in less than this"; otherwise stop


async def _sleep(seconds: float) -> None:  # one place to replace in tests
    await asyncio.sleep(seconds)


def _rate_limit_wait(r: httpx.Response) -> float | None:
    """Seconds GitHub asks us to wait, or None when this answer is not a rate limit."""
    if r.status_code not in (403, 429):
        return None
    if "retry-after" in r.headers:
        try:
            return max(0.0, float(r.headers["retry-after"]))
        except ValueError:
            return MAX_RATE_LIMIT_WAIT_S
    if r.headers.get("x-ratelimit-remaining") == "0":
        try:
            return max(0.0, float(r.headers.get("x-ratelimit-reset", "")) - time.time())
        except ValueError:
            return MAX_RATE_LIMIT_WAIT_S
    if r.status_code == 429 or "rate limit" in r.text[:500].lower():
        return MAX_RATE_LIMIT_WAIT_S
    return None


class GitHub(Gitea):
    """The same small set of calls against GitHub's REST API.

    Like Gitea above, there is deliberately no merge, approve, close, delete or
    admin call. The token should be a fine-grained token limited to the watched
    repositories (contents: write, pull requests: write, commit statuses: write).
    """

    backoff_s = 0.5  # first pause between retries of a 5xx or network error; doubles each time

    def __init__(self, api_url: str, token: str, timeout: float = 30.0, transport: httpx.AsyncBaseTransport | None = None):
        self.base_url = api_url.rstrip("/")
        headers = {"Accept": GITHUB_JSON, "X-GitHub-Api-Version": GITHUB_API_VERSION, "User-Agent": "greenlight-agent"}
        if token:
            headers["Authorization"] = f"Bearer {token}"
        self._client = httpx.AsyncClient(base_url=self.base_url, headers=headers, timeout=timeout, transport=transport)

    async def _req(self, method: str, path: str, *, raw: bool = False, **kw: Any) -> Any:
        """`raw=True` returns the body as text whatever its content type (for diffs)."""
        last: Exception | None = None
        waited = False
        attempt = 0
        while attempt < 3:
            try:
                r = await self._client.request(method, path, **kw)
            except httpx.TransportError as e:  # network blip: retry after a pause
                last = e
                attempt += 1
                if attempt < 3:
                    await _sleep(self.backoff_s * 2 ** (attempt - 1))
                continue
            wait = _rate_limit_wait(r)
            if wait is not None:
                if waited or wait >= MAX_RATE_LIMIT_WAIT_S:
                    raise ForgeError(f"GitHub rate limit reached on {method} {path} (HTTP {r.status_code}); "
                                     f"it resets in about {int(wait)} s. Greenlight stops instead of retrying.")
                waited = True
                await _sleep(wait + 1)
                continue
            if r.status_code >= 500:
                last = ForgeError(f"{method} {path}: HTTP {r.status_code}")
                attempt += 1
                if attempt < 3:
                    await _sleep(self.backoff_s * 2 ** (attempt - 1))
                continue
            if r.status_code >= 400:
                raise ForgeError(f"{method} {path}: HTTP {r.status_code}: {r.text[:300]}")
            if not r.content:
                return None
            if raw:
                return r.text
            return r.json() if "json" in r.headers.get("content-type", "") else r.text
        raise ForgeError(f"{method} {path} failed after retries: {last}")

    # --- reads -------------------------------------------------------------
    async def open_pulls(self, repo: str) -> list[PullRequest]:
        data = await self._req("GET", f"/repos/{repo}/pulls", params={"state": "open", "per_page": 50})
        return [PullRequest.from_api(repo, d) for d in data or []]

    async def pull_diff(self, repo: str, number: int) -> str:
        return await self._req("GET", f"/repos/{repo}/pulls/{number}", headers={"Accept": GITHUB_DIFF}, raw=True)

    async def comments(self, repo: str, number: int) -> list[dict]:
        return await self._req("GET", f"/repos/{repo}/issues/{number}/comments", params={"per_page": 100}) or []

    async def commit(self, repo: str, sha: str) -> dict:
        return await self._req("GET", f"/repos/{repo}/commits/{sha}")

    async def commit_diff(self, repo: str, sha: str) -> str:
        return await self._req("GET", f"/repos/{repo}/commits/{sha}", headers={"Accept": GITHUB_DIFF}, raw=True)

    # --- writes ------------------------------------------------------------
    async def review(self, repo: str, number: int, body: str, comments: list[dict], commit_id: str) -> dict:
        payload = {
            "body": body,
            "event": "COMMENT",  # never APPROVE or REQUEST_CHANGES: a person decides
            "commit_id": commit_id,
            "comments": [{"path": c["path"], "body": c["body"], "line": c["line"], "side": "RIGHT"} for c in comments],
        }
        return await self._req("POST", f"/repos/{repo}/pulls/{number}/reviews", json=payload)

    async def status(self, repo: str, sha: str, state: str, description: str, target_url: str = "") -> dict:
        state = "failure" if state == "warning" else state  # GitHub has no "warning" state
        return await super().status(repo, sha, state, description, target_url)


def make_forge(settings: "Settings", token: str = "") -> Gitea:
    """The client for the forge the settings name. `token` is the agent's token for it."""
    if settings.forge == "github":
        return GitHub(settings.github_api_url, token)
    return Gitea(settings.gitea_url, token)
