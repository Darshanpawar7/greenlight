"""Settings, read once from the environment (and `.env`).

Everything a judge might want to change is here, with a safe default.
"""

from __future__ import annotations

import os
import re
from dataclasses import dataclass, field
from pathlib import Path

from dotenv import load_dotenv

ROOT = Path(os.environ.get("GREENLIGHT_HOME", Path.cwd())).resolve()


def _int(name: str, default: int) -> int:
    raw = os.environ.get(name, "").strip()
    return int(raw) if raw else default


def _float(name: str, default: float) -> float:
    raw = os.environ.get(name, "").strip()
    return float(raw) if raw else default


def _str(name: str, default: str) -> str:
    return os.environ.get(name, "").strip() or default


class ConfigError(RuntimeError):
    """A setting has a value the agent cannot work with."""


FORGES = ("gitea", "github")


def _host(url: str) -> str:
    """The host name in a URL, without scheme, port or path."""
    return re.sub(r"^https?://", "", url).split("/")[0].split(":")[0]


@dataclass(frozen=True)
class Settings:
    # Model access. Either key is enough; with both, the second is the fallback.
    anthropic_api_key: str = ""
    gemini_api_key: str = ""
    provider: str = "auto"  # auto | anthropic | gemini
    anthropic_model: str = "claude-opus-5-5"
    anthropic_effort: str = "medium"
    gemini_model: str = "gemini-3.5-flash"
    gemini_fallback_model: str = "gemini-3.5-flash-lite"  # used when the main Gemini model stays overloaded; "" turns it off

    # The forge: a local Gitea by default, or GitHub (GREENLIGHT_FORGE=github).
    forge: str = "gitea"  # gitea | github
    gitea_url: str = "http://localhost:3000"
    gitea_public_url: str = "http://localhost:3000"
    github_token: str = field(default="", repr=False)  # the token's owner must be bot_username
    github_api_url: str = "https://api.github.com"
    github_web_url: str = "https://github.com"
    repos: tuple[str, ...] = ("acme/shiptime",)

    # Where the agent keeps its files.
    state_dir: Path = ROOT / "state"
    traces_dir: Path = ROOT / "traces"
    work_dir: Path = ROOT / "state" / "work"

    # Sandbox for running a repository's tests.
    sandbox_image: str = "greenlight-sandbox:1"
    sandbox_timeout_s: int = 180
    sandbox_memory: str = "1g"
    sandbox_cpus: str = "1.5"

    # Hard limits for one run. The run stops cleanly when any is reached.
    max_llm_turns: int = 30
    max_cost_usd: float = 0.50
    total_budget_usd: float = 30.0  # across all runs, kept in state/runs.json
    max_run_seconds: int = 900
    max_fix_attempts: int = 2

    # Patch limits (checked in code before anything is pushed).
    max_files_changed: int = 4
    max_lines_changed: int = 80

    # Dashboard and watcher.
    dashboard_host: str = "127.0.0.1"
    dashboard_port: int = 8700
    poll_seconds: int = 5
    max_comments_per_pr_per_hour: int = 6

    bot_username: str = "greenlight-bot"
    # Only comments from these accounts count as CI reports (they can start an investigation).
    ci_users: tuple[str, ...] = ("ci-bot", "github-actions[bot]")
    extra_secret_names: tuple[str, ...] = field(default_factory=tuple)

    @property
    def git_base_url(self) -> str:
        """Where `git clone` goes: the forge's web address, no trailing slash."""
        return self.github_web_url if self.forge == "github" else self.gitea_url

    @property
    def public_url(self) -> str:
        """The forge address shown to people."""
        return self.github_web_url if self.forge == "github" else self.gitea_public_url

    @property
    def forge_hosts(self) -> frozenset[str]:
        """Host names the agent may mention in what it sends out."""
        urls = (self.github_web_url, self.github_api_url) if self.forge == "github" else (self.gitea_url, self.gitea_public_url)
        return frozenset(_host(u) for u in urls)

    @property
    def shareable_dashboard_url(self) -> str:
        """The dashboard address to put on a pull request, or "" when only this machine could open it
        and the pull request is on a public forge."""
        local = self.dashboard_host in ("0.0.0.0", "127.0.0.1", "localhost")
        return "" if self.forge == "github" and local else self.dashboard_url

    @property
    def dashboard_url(self) -> str:
        host = "localhost" if self.dashboard_host in ("0.0.0.0", "127.0.0.1") else self.dashboard_host
        return f"http://{host}:{self.dashboard_port}"


def load_settings(env_file: str | os.PathLike | None = None) -> Settings:
    load_dotenv(env_file or ROOT / ".env", override=False)
    state_dir = Path(_str("GREENLIGHT_STATE_DIR", str(ROOT / "state"))).resolve()
    forge = _str("GREENLIGHT_FORGE", "gitea").lower()
    if forge not in FORGES:
        raise ConfigError(f"GREENLIGHT_FORGE must be one of {', '.join(FORGES)}, not {forge!r}")
    return Settings(
        forge=forge,
        github_token=os.environ.get("GREENLIGHT_GITHUB_TOKEN", "").strip(),
        github_api_url=_str("GREENLIGHT_GITHUB_API_URL", "https://api.github.com").rstrip("/"),
        github_web_url=_str("GREENLIGHT_GITHUB_URL", "https://github.com").rstrip("/"),
        anthropic_api_key=os.environ.get("ANTHROPIC_API_KEY", "").strip(),
        gemini_api_key=(os.environ.get("GEMINI_API_KEY", "") or os.environ.get("GOOGLE_API_KEY", "")).strip(),
        provider=_str("GREENLIGHT_PROVIDER", "auto").lower(),
        anthropic_model=_str("GREENLIGHT_ANTHROPIC_MODEL", "claude-opus-5-5"),
        anthropic_effort=_str("GREENLIGHT_ANTHROPIC_EFFORT", "medium"),
        gemini_model=_str("GREENLIGHT_GEMINI_MODEL", "gemini-3.5-flash"),
        gemini_fallback_model=_str("GREENLIGHT_GEMINI_FALLBACK_MODEL", "gemini-3.5-flash-lite"),
        gitea_url=_str("GITEA_URL", "http://localhost:3000").rstrip("/"),
        gitea_public_url=_str("GITEA_PUBLIC_URL", _str("GITEA_URL", "http://localhost:3000")).rstrip("/"),
        repos=tuple(r.strip() for r in _str("GREENLIGHT_REPOS", "acme/shiptime,acme/webapp,replay/cve-bin-tool,replay/markdown").split(",") if r.strip()),
        state_dir=state_dir,
        traces_dir=Path(_str("GREENLIGHT_TRACES_DIR", str(ROOT / "traces"))).resolve(),
        work_dir=Path(_str("GREENLIGHT_WORK_DIR", str(state_dir / "work"))).resolve(),
        sandbox_image=_str("GREENLIGHT_SANDBOX_IMAGE", "greenlight-sandbox:1"),
        sandbox_timeout_s=_int("GREENLIGHT_SANDBOX_TIMEOUT", 180),
        max_llm_turns=_int("GREENLIGHT_MAX_LLM_TURNS", 30),
        max_cost_usd=_float("GREENLIGHT_MAX_COST_USD", 0.50),
        total_budget_usd=_float("GREENLIGHT_TOTAL_BUDGET_USD", 30.0),
        max_run_seconds=_int("GREENLIGHT_MAX_RUN_SECONDS", 900),
        max_fix_attempts=_int("GREENLIGHT_MAX_FIX_ATTEMPTS", 2),
        max_files_changed=_int("GREENLIGHT_MAX_FILES_CHANGED", 4),
        max_lines_changed=_int("GREENLIGHT_MAX_LINES_CHANGED", 80),
        dashboard_host=_str("GREENLIGHT_DASHBOARD_HOST", "127.0.0.1"),
        dashboard_port=_int("GREENLIGHT_DASHBOARD_PORT", 8700),
        poll_seconds=_int("GREENLIGHT_POLL_SECONDS", 5),
        bot_username=_str("GREENLIGHT_BOT_USER", "greenlight-bot"),
        ci_users=tuple(u.strip() for u in _str("GREENLIGHT_CI_USERS", "ci-bot,github-actions[bot]").split(",") if u.strip()),
        extra_secret_names=tuple(
            n.strip() for n in _str("GREENLIGHT_SECRET_NAMES", "").split(",") if n.strip()
        ),
    )
