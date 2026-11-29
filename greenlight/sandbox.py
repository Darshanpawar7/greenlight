"""Runs a repository's tests in a locked-down, throwaway container.

- no network at all (`--network none`)
- no host folders mounted: the code is copied in as a tar stream
- no API keys or tokens: the container gets only CI, TZ and similar
- all capabilities dropped, no privilege escalation, CPU/memory/process limits
- a hard timeout, and `docker kill` on timeout or when the kill switch fires
"""

from __future__ import annotations

import asyncio
import io
import re
import tarfile
import tomllib
from dataclasses import dataclass, field
from pathlib import Path

from .proc import ProcResult, clean_env, run

SKIP_DIRS = {".git", "node_modules", "__pycache__", ".pytest_cache", ".venv", "venv"}


@dataclass
class RepoConfig:
    test_command: str = "python -m pytest -q -rfE -p no:cacheprovider"
    language: str = "python"
    env: dict[str, str] = field(default_factory=dict)
    image: str = ""  # optional, from the base branch; policy.check_image decides if it may be used

    @classmethod
    def load(cls, workspace: Path) -> "RepoConfig":
        cfg = cls()
        path = workspace / ".greenlight.toml"
        if path.exists():
            data = tomllib.loads(path.read_text(encoding="utf-8"))
            tests = data.get("tests", {})
            cfg.test_command = tests.get("command", cfg.test_command)
            cfg.language = tests.get("language", cfg.language)
            cfg.env = {str(k): str(v) for k, v in tests.get("env", {}).items()}
            cfg.image = str(tests.get("image", "")).strip()
        elif (workspace / "package.json").exists():
            cfg.test_command, cfg.language = "node --test", "node"
        return cfg


@dataclass
class TestRun:
    command: str
    env: dict[str, str]
    exit_code: int
    timed_out: bool
    output: str
    failed: list[str]
    passed_count: int | None
    failed_count: int | None
    not_run: int = 0  # skipped, expected-to-fail and todo tests
    teardown_errors: int = 0  # pytest counts such a test as passed and also lists it as an error

    @property
    def green(self) -> bool:
        return self.exit_code == 0 and not self.timed_out

    def tail(self, lines: int = 120) -> str:
        return "\n".join(self.output.splitlines()[-lines:])


def _tar_workspace(workspace: Path) -> bytes:
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w") as tar:
        for path in sorted(workspace.rglob("*")):
            rel = path.relative_to(workspace)
            if any(part in SKIP_DIRS for part in rel.parts) or path.is_symlink():
                continue
            info = tar.gettarinfo(str(path), arcname=rel.as_posix())
            info.uid = info.gid = 1000
            info.uname = info.gname = "sandbox"
            if path.is_file():
                with path.open("rb") as fh:
                    tar.addfile(info, fh)
            elif path.is_dir():
                tar.addfile(info)
    return buf.getvalue()


PYTEST_FAILED = re.compile(r"^(?:FAILED|ERROR) (\S+)", re.M)  # one space: captured log lines are padded wider
PYTEST_SUMMARY_HEADER = "short test summary info"
PYTEST_NOT_RUN = re.compile(r"(\d+) (?:skipped|xfailed)")
NODE_NOT_RUN = re.compile(r"^(?:#|ℹ) (?:skipped|todo) (\d+)", re.M)
NODE_FAILED = re.compile(r"^\s*not ok \d+ - (.+)$", re.M)
NODE_SPEC_FAILED = re.compile(r"^\s*✖ (.+?)(?: \([\d.]+ms\))?$", re.M)
PYTEST_SUMMARY = re.compile(r"(\d+) failed|(\d+) passed")


def parse_failures(output: str) -> tuple[list[str], int | None, int | None]:
    cut = output.rfind(PYTEST_SUMMARY_HEADER)
    failed = PYTEST_FAILED.findall(output[cut:] if cut >= 0 else output) or [f.strip() for f in NODE_FAILED.findall(output)]
    if not failed:
        failed = [f.strip() for f in NODE_SPEC_FAILED.findall(output) if not f.strip().startswith("failing tests")]
    passed = failed_n = None
    for f, p in PYTEST_SUMMARY.findall(output):
        if f:
            failed_n = int(f)
        if p:
            passed = int(p)
    m = re.search(r"^(?:#|ℹ) pass (\d+)", output, re.M)
    if m:
        passed = int(m.group(1))
    m = re.search(r"^(?:#|ℹ) fail (\d+)", output, re.M)
    if m:
        failed_n = int(m.group(1))
    seen, uniq = set(), []
    for f in failed:
        if f not in seen:
            seen.add(f)
            uniq.append(f)
    return uniq, passed, failed_n


def not_run_count(output: str) -> int:
    """Tests the runner reports as not really run. A "fix" must not make this grow."""
    node = NODE_NOT_RUN.findall(output)
    if node:
        return sum(int(n) for n in node)
    last = output.strip().splitlines()[-1:] or [""]
    return sum(int(n) for n in PYTEST_NOT_RUN.findall(last[0]))


class Sandbox:
    def __init__(self, image: str, timeout_s: int = 180, memory: str = "1g", cpus: str = "1.5"):
        self.image, self.timeout_s, self.memory, self.cpus = image, timeout_s, memory, cpus
        self._n = 0

    async def available(self) -> tuple[bool, str]:
        res = await run(["docker", "image", "inspect", self.image, "--format", "{{.Id}}"], env=clean_env(), timeout=30)
        return res.ok, res.out.strip()[:80]

    async def run_tests(self, workspace: Path, run_id: str, cfg: RepoConfig, selector: str = "",
                        env: dict[str, str] | None = None) -> TestRun:
        self._n += 1
        name = f"gl-{run_id}-{self._n}"
        command = cfg.test_command + (f" {selector}" if selector else "")
        merged_env = {"CI": "true", "TZ": "UTC", **cfg.env, **(env or {})}
        image = cfg.image or self.image
        # --pull never: only images already built on this machine; a config can't make Docker download one
        args = ["docker", "create", "--pull", "never", "--name", name, "--network", "none",
                "--memory", self.memory, "--cpus", self.cpus, "--pids-limit", "256",
                "--cap-drop", "ALL", "--security-opt", "no-new-privileges",
                "--user", "1000:1000", "-w", "/work", "--label", "greenlight=sandbox"]
        for k, v in merged_env.items():
            args += ["-e", f"{k}={v}"]
        args += [image, "sh", "-c", command]

        async def kill() -> None:
            await run(["docker", "rm", "-f", name], env=clean_env(), timeout=30)

        created = await run(args, env=clean_env(), timeout=60)
        if not created.ok:
            raise RuntimeError(f"could not create the sandbox: {created.out.strip()[-300:]}")
        try:
            archive = await asyncio.to_thread(_tar_workspace, workspace)  # off the event loop: the kill switch stays live
            copied = await run(["docker", "cp", "-", f"{name}:/work"], env=clean_env(), timeout=60,
                               stdin=archive, on_cancel=kill)
            if not copied.ok:
                raise RuntimeError(f"could not copy code into the sandbox: {copied.out.strip()[-300:]}")
            res: ProcResult = await run(["docker", "start", "-a", name], env=clean_env(),
                                        timeout=self.timeout_s, on_cancel=kill)
        finally:
            await kill()
        failed, passed, failed_n = parse_failures(res.out)
        return TestRun(command, merged_env, res.code, res.timed_out, res.out[-20000:], failed, passed, failed_n,
                       not_run_count(res.out), res.out.count("ERROR at teardown of "))
