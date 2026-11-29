"""A small Gitea API client: only the calls the agent needs.

There is deliberately no merge, approve, close, delete or admin call here.
The agent cannot do what this file does not offer.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

import httpx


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
        return cls(
            repo=repo,
            number=d["number"],
            title=d.get("title") or "",
            body=d.get("body") or "",
            author=(d.get("user") or {}).get("login", ""),
            head_ref=d["head"]["ref"],
            head_sha=d["head"]["sha"],
            head_repo=((d["head"].get("repo") or {}).get("full_name") or repo),
            base_ref=d["base"]["ref"],
            base_sha=d["base"]["sha"],
            html_url=d.get("html_url", ""),
            state=d.get("state", ""),
        )


class Gitea:
    def __init__(self, base_url: str, token: str, timeout: float = 30.0):
        self.base_url = base_url.rstrip("/")
        self._client = httpx.AsyncClient(
            base_url=self.base_url + "/api/v1",
            headers={"Authorization": f"token {token}", "Accept": "application/json"},
            timeout=timeout,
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
