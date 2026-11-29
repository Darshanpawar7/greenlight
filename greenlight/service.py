"""Wires the pieces together: the watcher loop and single runs."""

from __future__ import annotations

import asyncio
import os
import time
from dataclasses import dataclass

from .bootstrap import load_sandbox
from .config import Settings
from .control import Bus, KillSwitch
from .forge import ForgeError, Gitea, make_forge
from .gitops import BOT_EMAIL
from .llm import build_router
from .runner import Run, RunResult, StateStore
from .sandbox import Sandbox


@dataclass
class Service:
    settings: Settings
    bus: Bus
    ks: KillSwitch
    state: StateStore
    forge: Gitea
    bot_token: str
    sandbox: Sandbox
    current_run: str = ""
    status: str = "idle"
    last_poll: float = 0.0
    last_error: str = ""

    @classmethod
    def create(cls, settings: Settings, bus: Bus | None = None) -> "Service":
        if settings.forge == "github":
            token = settings.github_token
            if not token:
                raise RuntimeError("no GitHub token: set GREENLIGHT_GITHUB_TOKEN (a fine-grained token for the watched repositories)")
        else:
            token = os.environ.get("GITEA_BOT_TOKEN", "").strip() or load_sandbox(settings).get("tokens", {}).get(settings.bot_username, "")
            if not token:
                raise RuntimeError("no token for the agent's Gitea account: run `greenlight setup` (or set GITEA_BOT_TOKEN)")
        settings.traces_dir.mkdir(parents=True, exist_ok=True)
        return cls(settings, bus or Bus(), KillSwitch(settings.state_dir), StateStore(settings.state_dir / "runs.json"),
                   make_forge(settings, token), token,
                   Sandbox(settings.sandbox_image, settings.sandbox_timeout_s, settings.sandbox_memory, settings.sandbox_cpus))

    def publish_status(self) -> None:
        self.bus.publish({"kind": "service", "data": self.snapshot()})

    def snapshot(self) -> dict:
        s = self.settings
        provider = "anthropic" if s.anthropic_api_key and s.provider != "gemini" else ("gemini" if s.gemini_api_key else "none")
        model = s.anthropic_model if provider == "anthropic" else s.gemini_model
        fallback = "gemini" if provider == "anthropic" and s.gemini_api_key else ("anthropic" if provider == "gemini" and s.anthropic_api_key else "")
        return {"status": "killed" if self.ks.engaged else self.status, "current_run": self.current_run,
                "kill_reason": self.ks.reason() if self.ks.engaged else "", "repos": list(s.repos),
                "provider": provider, "model": model, "fallback": fallback,
                "spend_usd": round(self.state.total_spend(), 4), "total_budget_usd": s.total_budget_usd,
                "run_budget_usd": s.max_cost_usd, "max_turns": s.max_llm_turns, "max_seconds": s.max_run_seconds,
                "gitea": s.public_url, "last_poll": self.last_poll, "last_error": self.last_error,
                "runs": self._runs()}

    def _runs(self) -> list[dict]:
        """This install's runs, plus the real runs committed in traces/ (so a fresh clone already has some to open)."""
        from .replay import summarize_traces

        folder = self.settings.traces_dir
        key = tuple(sorted(p.name for p in folder.glob("run-*.jsonl"))) if folder.exists() else ()
        if getattr(self, "_recorded_key", None) != key:
            self._recorded_key, self._recorded = key, summarize_traces(folder) if folder.exists() else []
        own = self.state.data.get("runs", [])
        seen = {r["run_id"] for r in own}
        merged = [r for r in self._recorded if r["run_id"] not in seen] + own
        return sorted(merged, key=lambda r: r["run_id"])[-60:]

    async def run_one(self, repo: str, number: int) -> RunResult:
        self.ks.check()
        router = build_router(self.settings)
        run = Run(self.settings, self.forge, self.bot_token, self.sandbox, router, self.ks, self.bus, self.state, repo, number)
        self.current_run, self.status = run.run_id, "running"
        self.publish_status()
        task = asyncio.current_task()
        if task:
            self.ks.track(task)
        try:
            return await run.execute()
        finally:
            self.current_run, self.status = "", "watching"
            self.publish_status()

    async def _is_own_commit(self, repo: str, sha: str) -> bool:
        try:
            c = await self.forge.commit(repo, sha)
        except ForgeError:
            return False
        author = ((c.get("commit") or {}).get("author") or {}).get("email", "")
        # Compare with the address Greenlight commits under, not the account name: on GitHub the
        # account is the token owner's own login, and that person's own commits must still be reviewed.
        return author.strip().lower() == BOT_EMAIL

    async def poll_once(self) -> list[tuple[str, int, str]]:
        todo = []
        for repo in self.settings.repos:
            try:
                pulls = await self.forge.open_pulls(repo)
            except ForgeError as e:
                self.last_error = str(e)[:200]
                continue
            for pr in pulls:
                key = f"{repo}#{pr.number}"
                if self.state.seen(key, pr.head_sha):
                    continue
                if await self._is_own_commit(repo, pr.head_sha):
                    # Our own fix commit: never review ourselves (no loops).
                    self.state.mark(key, pr.head_sha)
                    continue
                todo.append((repo, pr.number, pr.head_sha))
        self.last_poll = time.time()
        return todo

    async def watch(self, once: bool = False, log=print) -> None:
        self.status = "watching"
        self.publish_status()
        log(f"Watching {', '.join(self.settings.repos)} every {self.settings.poll_seconds} s. Dashboard: {self.settings.dashboard_url}")
        while True:
            if self.ks.engaged:
                self.publish_status()
                await asyncio.sleep(2)
                continue
            try:
                items = await self.poll_once()
            except Exception as e:  # a poll error must not stop the watcher
                self.last_error = f"{type(e).__name__}: {e}"[:200]
                items = []
            for repo, number, sha in items:
                if self.ks.engaged:
                    break
                log(f"New commit {sha[:8]} on {repo}#{number}: starting a run")
                self.state.mark(f"{repo}#{number}", sha)
                task = asyncio.create_task(self.run_one(repo, number))
                try:
                    result = await task
                    log(f"{repo}#{number}: {result.outcome} in {result.seconds} s, ${result.cost_usd:.3f} (trace {result.trace_path})")
                except asyncio.CancelledError:
                    if asyncio.current_task().cancelling():
                        raise
                    log(f"{repo}#{number}: stopped by the kill switch")
                except Exception as e:
                    log(f"{repo}#{number}: run failed: {e}")
            self.publish_status()
            if once:
                return
            await asyncio.sleep(self.settings.poll_seconds)
