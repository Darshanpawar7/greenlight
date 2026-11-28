"""The kill switch and the live event bus.

Kill switch: one call stops everything. The running task is cancelled at once,
which aborts the model request in flight and `docker kill`s the sandbox. The
switch stays latched (a file on disk) until someone runs `greenlight resume`,
so nothing restarts by itself.
"""

from __future__ import annotations

import asyncio
import json
import time
from pathlib import Path
from typing import Any


class Killed(Exception):
    """Raised when the kill switch is on; no further actions are taken."""


class KillSwitch:
    def __init__(self, state_dir: Path):
        self.flag = state_dir / "KILLED"
        self.flag.parent.mkdir(parents=True, exist_ok=True)
        self._tasks: set[asyncio.Task] = set()

    @property
    def engaged(self) -> bool:
        return self.flag.exists()

    def reason(self) -> str:
        try:
            return json.loads(self.flag.read_text(encoding="utf-8")).get("reason", "")
        except Exception:
            return ""

    def check(self) -> None:
        if self.engaged:
            raise Killed(self.reason() or "kill switch engaged")

    def track(self, task: asyncio.Task) -> None:
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    def engage(self, reason: str, by: str = "operator") -> int:
        self.flag.write_text(json.dumps({"reason": reason, "by": by, "at": time.time()}), encoding="utf-8")
        n = 0
        for t in list(self._tasks):
            if not t.done():
                t.cancel()
                n += 1
        return n

    def release(self) -> None:
        self.flag.unlink(missing_ok=True)


class Bus:
    """Fan-out of trace records and status updates to dashboard clients."""

    def __init__(self, keep: int = 4000):
        self.subscribers: set[asyncio.Queue] = set()
        self.history: list[dict] = []
        self.keep = keep

    def publish(self, record: dict[str, Any]) -> None:
        self.history.append(record)
        if len(self.history) > self.keep:
            del self.history[: len(self.history) - self.keep]
        for q in list(self.subscribers):
            try:
                q.put_nowait(record)
            except asyncio.QueueFull:
                pass

    def subscribe(self) -> asyncio.Queue:
        q: asyncio.Queue = asyncio.Queue(maxsize=2000)
        self.subscribers.add(q)
        return q

    def unsubscribe(self, q: asyncio.Queue) -> None:
        self.subscribers.discard(q)
