"""The audit trail: one append-only JSONL file per run, hash-chained.

Every record carries the SHA-256 of the record before it, so a file that was
edited after the fact fails `greenlight replay --verify`. Secrets are redacted
before anything is written.
"""

from __future__ import annotations

import hashlib
import json
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable

GENESIS = "0" * 64


def _canonical(obj: Any) -> str:
    return json.dumps(obj, sort_keys=True, ensure_ascii=False, separators=(",", ":"), default=str)


@dataclass
class Trace:
    run_id: str
    path: Path
    redact: Callable[[str], str] = lambda s: s
    listeners: list[Callable[[dict], None]] = field(default_factory=list)
    _seq: int = 0
    _prev: str = GENESIS
    _t0: float = field(default_factory=time.time)

    def __post_init__(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)

    def _scrub(self, value: Any) -> Any:
        if isinstance(value, str):
            return self.redact(value)
        if isinstance(value, dict):
            return {k: self._scrub(v) for k, v in value.items()}
        if isinstance(value, (list, tuple)):
            return [self._scrub(v) for v in value]
        return value

    @property
    def head(self) -> str:
        """Hash of the newest record: everything before it is fixed by the chain."""
        return self._prev

    def emit(self, kind: str, phase: str = "", **data: Any) -> dict:
        self._seq += 1
        record = {
            "seq": self._seq,
            "ts": round(time.time(), 3),
            "t": round(time.time() - self._t0, 3),
            "run_id": self.run_id,
            "kind": kind,
            "phase": phase,
            "data": self._scrub(data),
            "prev": self._prev,
        }
        record["hash"] = hashlib.sha256(_canonical(record).encode()).hexdigest()
        self._prev = record["hash"]
        with self.path.open("a", encoding="utf-8", newline="\n") as fh:
            fh.write(_canonical(record) + "\n")
        for listener in list(self.listeners):
            try:
                listener(record)
            except Exception:  # a broken listener must never stop the run
                pass
        return record


def read_trace(path: str | Path) -> list[dict]:
    lines = Path(path).read_text(encoding="utf-8").splitlines()
    return [json.loads(line) for line in lines if line.strip()]


def verify_chain(records: list[dict]) -> tuple[bool, str]:
    prev = GENESIS
    for rec in records:
        if rec.get("prev") != prev:
            return False, f"record {rec.get('seq')}: previous hash does not match"
        body = {k: v for k, v in rec.items() if k != "hash"}
        digest = hashlib.sha256(_canonical(body).encode()).hexdigest()
        if digest != rec.get("hash"):
            return False, f"record {rec.get('seq')}: contents were changed after writing"
        prev = rec["hash"]
    return True, f"{len(records)} records, chain intact"
