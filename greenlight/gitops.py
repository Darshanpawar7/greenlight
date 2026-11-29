"""Git, run on the host, with the token kept out of URLs and config files."""

from __future__ import annotations

import base64
from pathlib import Path

from .proc import ProcResult, clean_env, run


BOT_NAME = "greenlight-bot"
BOT_EMAIL = "greenlight-bot@greenlight.test"  # every commit Greenlight makes carries this author address


class GitError(RuntimeError):
    pass


class Repo:
    def __init__(self, path: Path, auth_user: str = "", auth_token: str = ""):
        self.path = path
        self._header = ""
        if auth_token:
            raw = base64.b64encode(f"{auth_user}:{auth_token}".encode()).decode()
            self._header = f"Authorization: Basic {raw}"

    def _args(self, *args: str) -> list[str]:
        # `credential.helper=` switches every configured helper off: if our header is refused, git must
        # fail rather than fall back to a stored login (Git Credential Manager holds the user's own).
        # No hooks, no file monitor and no symlinks: nothing a repository holds can make this host run or follow it.
        base = ["git", "-c", "core.autocrlf=false", "-c", "advice.detachedHead=false", "-c", "credential.helper=",
                "-c", "core.fsmonitor=false", "-c", "core.hooksPath=/dev/null", "-c", "core.symlinks=false"]
        if self._header:
            base += ["-c", f"http.extraHeader={self._header}"]
        return base + list(args)

    async def git(self, *args: str, check: bool = True, timeout: float = 120) -> ProcResult:
        res = await run(self._args(*args), cwd=str(self.path), env=clean_env({"GCM_INTERACTIVE": "never"}), timeout=timeout)
        if check and not res.ok:
            raise GitError(f"git {' '.join(args[:2])} failed: {res.out.strip()[-400:]}")
        return res

    @classmethod
    async def clone(cls, url: str, dest: Path, auth_user: str = "", auth_token: str = "") -> "Repo":
        dest.parent.mkdir(parents=True, exist_ok=True)
        repo = cls(dest.parent, auth_user, auth_token)
        await repo.git("clone", "--quiet", "--no-tags", url, dest.name, timeout=180)
        out = cls(dest, auth_user, auth_token)
        await out.git("config", "user.name", BOT_NAME)
        await out.git("config", "user.email", BOT_EMAIL)
        return out

    async def fetch(self, ref: str) -> None:
        await self.git("fetch", "--quiet", "origin", ref, timeout=180)

    async def checkout(self, ref: str) -> None:
        await self.git("checkout", "--quiet", "--force", ref)
        await self.git("clean", "-fdq")

    async def head(self) -> str:
        return (await self.git("rev-parse", "HEAD")).out.strip()

    async def diff(self) -> str:
        """Everything a commit would contain, new files included: what is checked is what gets committed."""
        await self.git("add", "-A")
        try:
            return (await self.git("diff", "--cached", "--no-color", "--no-ext-diff")).out
        finally:
            await self.git("reset", "-q")

    async def changed_files(self) -> list[str]:
        out = (await self.git("status", "--porcelain")).out
        return [line[3:].strip() for line in out.splitlines() if line.strip()]

    async def stash(self) -> None:
        await self.git("stash", "push", "--include-untracked", "--quiet")

    async def unstash(self) -> None:
        await self.git("stash", "pop", "--quiet")

    async def reset_hard(self) -> None:
        await self.git("reset", "--quiet", "--hard")
        await self.git("clean", "-fdq")

    async def commit_all(self, message: str) -> str:
        await self.git("add", "-A")
        await self.git("commit", "--quiet", "-m", message)
        return await self.head()

    async def push(self, branch: str) -> None:
        # A plain push: if the remote moved, git refuses. Never --force.
        await self.git("push", "--quiet", "origin", f"HEAD:refs/heads/{branch}", timeout=180)

    async def remote_head(self, branch: str) -> str:
        out = (await self.git("ls-remote", "origin", f"refs/heads/{branch}")).out.strip()
        return out.split()[0] if out else ""
