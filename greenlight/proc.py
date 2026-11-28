"""Running subprocesses so that a kill really kills them.

If the task running `run()` is cancelled (the kill switch), the child process
is terminated before the cancellation goes on. No orphaned work is left behind.
"""

from __future__ import annotations

import asyncio
import os
from dataclasses import dataclass


@dataclass
class ProcResult:
    code: int
    out: str
    timed_out: bool = False

    @property
    def ok(self) -> bool:
        return self.code == 0 and not self.timed_out


async def run(args: list[str], cwd: str | None = None, env: dict[str, str] | None = None,
              timeout: float = 120.0, stdin: bytes | None = None, on_cancel=None) -> ProcResult:
    proc = await asyncio.create_subprocess_exec(
        *args, cwd=cwd, env=env,
        stdin=asyncio.subprocess.PIPE if stdin is not None else asyncio.subprocess.DEVNULL,
        stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT,
    )
    try:
        out, _ = await asyncio.wait_for(proc.communicate(stdin), timeout=timeout)
        return ProcResult(proc.returncode or 0, out.decode("utf-8", "replace"))
    except asyncio.TimeoutError:
        _kill(proc)
        if on_cancel:
            await on_cancel()
        await proc.wait()
        return ProcResult(124, "", timed_out=True)
    except asyncio.CancelledError:
        _kill(proc)
        if on_cancel:
            try:
                await asyncio.shield(on_cancel())
            except Exception:
                pass
        raise


def _kill(proc: asyncio.subprocess.Process) -> None:
    try:
        proc.kill()
    except ProcessLookupError:
        pass


def clean_env(extra: dict[str, str] | None = None) -> dict[str, str]:
    """A minimal environment: no API keys or tokens reach child processes."""
    keep = {"PATH", "SYSTEMROOT", "COMSPEC", "TEMP", "TMP", "HOME", "USERPROFILE", "LANG",
            "DOCKER_HOST", "DOCKER_CONFIG", "DOCKER_CERT_PATH", "DOCKER_TLS_VERIFY", "PROGRAMDATA",
            "APPDATA", "LOCALAPPDATA", "XDG_RUNTIME_DIR"}
    env = {k: v for k, v in os.environ.items() if k.upper() in keep}
    env["GIT_TERMINAL_PROMPT"] = "0"
    if extra:
        env.update(extra)
    return env
