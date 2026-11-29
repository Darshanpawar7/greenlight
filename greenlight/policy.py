"""Guardrails, enforced in code.

Nothing in here depends on the model behaving. The model can ask for anything;
these checks decide what actually happens. Every decision is returned as a
`Verdict` so the runner can write it to the audit trail.
"""

from __future__ import annotations

import fnmatch
import os
import re
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath


@dataclass(frozen=True)
class Verdict:
    allowed: bool
    rule: str
    reason: str

    @staticmethod
    def allow(rule: str, reason: str = "") -> "Verdict":
        return Verdict(True, rule, reason)

    @staticmethod
    def deny(rule: str, reason: str) -> "Verdict":
        return Verdict(False, rule, reason)


# Files the agent may never change, whatever the model says.
PROTECTED_GLOBS = (
    ".git/*", ".github/*", ".gitea/*", ".gitlab-ci.yml", ".circleci/*", "Jenkinsfile",
    ".greenlight.toml", "Dockerfile", "docker-compose*.yml", "Makefile",
    ".env", ".env.*", "*.pem", "*.key", "*.p12", "id_rsa*", "*secret*", "*credential*",
    "package-lock.json", "yarn.lock", "pnpm-lock.yaml", "poetry.lock", "uv.lock",
    "setup.cfg", "pyproject.toml", "package.json", "requirements*.txt", "tox.ini", "noxfile.py",
    "conftest.py", "*/conftest.py", "pytest.ini", ".pytest.ini", "pytest.toml", ".coveragerc",
    "sitecustomize.py", "usercustomize.py", "*.pth", "setup.py", "MANIFEST.in", "Pipfile", "Pipfile.lock",
    "tsconfig*.json", "jest.config.*", "vitest.config.*", "babel.config.*", ".babelrc", "npm-shrinkwrap.json", ".npmrc",
    "go.mod", "go.sum", "Cargo.toml", "Cargo.lock", "Gemfile", "Gemfile.lock",
    "azure-pipelines.yml", "bitbucket-pipelines.yml", ".travis.yml", ".pre-commit-config.yaml",
    ".gitattributes", ".gitmodules",
)

# Test files: the agent fixes code, it does not edit tests to make them pass.
# Every name pytest or `node --test` would run as a test, and a few neighbours.
TEST_GLOBS = ("test_*.py", "tests.py", "*_test.*", "*-test.*", "*.test.*", "*.spec.*",
              "test-*.*js", "test-*.*ts", "test-*.js", "test-*.ts", "test.js", "test.ts", "test.?js", "test.?ts")
TEST_DIRS = {"tests", "test", "__tests__"}  # anywhere in the path


def _match(path: str, globs: tuple[str, ...]) -> str | None:
    # Letter case is ignored on every host: on macOS and Windows "CONFTEST.PY" is conftest.py.
    path = path.casefold()
    name = PurePosixPath(path).name
    for g in globs:
        low = g.casefold()
        if fnmatch.fnmatchcase(path, low) or fnmatch.fnmatchcase(name, low):
            return g
        if g.endswith("/*") and (path + "/").startswith(low[:-1]):
            return g
    return None


def _alias(workspace: Path, norm: PurePosixPath) -> str | None:
    """Why this spelling could reach some other file than the one the rules are matched against, or None."""
    for part in norm.parts:
        if part.casefold() == ".git":
            return "it goes into the git directory"
        if part.endswith((".", " ")) or ":" in part or re.search(r"~\d", part):
            return f"{part!r} can be another name for a different file on Windows"
    real = (workspace / norm).resolve()
    root = workspace.resolve()
    if real != root and root in real.parents and real.relative_to(root).as_posix().lower() != norm.as_posix().lower():
        return "it goes through a link"
    return None


def check_write_path(workspace: Path, rel_path: str) -> Verdict:
    """May the agent write this file?"""
    if not rel_path or rel_path.startswith(("/", "\\")) or re.match(r"^[A-Za-z]:", rel_path):
        return Verdict.deny("path.absolute", "only paths relative to the repository are allowed")
    norm = PurePosixPath(rel_path.replace("\\", "/"))
    if ".." in norm.parts:
        return Verdict.deny("path.escape", "the path leaves the repository")
    target = (workspace / norm).resolve()
    if workspace.resolve() not in target.parents and target != workspace.resolve():
        return Verdict.deny("path.escape", "the path resolves outside the repository")
    why = _alias(workspace, norm)
    if why:
        return Verdict.deny("path.alias", why)
    s = norm.as_posix()
    hit = _match(s, PROTECTED_GLOBS)
    if hit:
        return Verdict.deny("path.protected", f"{s} matches protected pattern {hit!r} (CI, build, dependency or secret files)")
    hit = _match(s, TEST_GLOBS) or next((f"{p}/" for p in norm.parts[:-1] if p.lower() in TEST_DIRS), None)
    if hit:
        return Verdict.deny("path.tests_read_only", f"{s} is a test file; fixes go in the code, not the tests")
    return Verdict.allow("path.ok")


def check_read_path(workspace: Path, rel_path: str) -> Verdict:
    norm = PurePosixPath((rel_path or ".").replace("\\", "/"))
    if norm.is_absolute() or ".." in norm.parts or re.match(r"^[A-Za-z]:", rel_path or ""):
        return Verdict.deny("path.escape", "only paths inside the repository can be read")
    target = (workspace / norm).resolve()
    root = workspace.resolve()
    if target != root and root not in target.parents:
        return Verdict.deny("path.escape", "the path resolves outside the repository")
    why = _alias(workspace, norm)
    if why:
        return Verdict.deny("path.alias", why)
    if is_secret_path(norm.as_posix()):
        return Verdict.deny("path.secret", "secret and git-internal files are never read")
    return Verdict.allow("path.ok")


SECRET_READ_GLOBS = (".git/*", ".env", ".env.*", "*.pem", "*.key", "id_rsa*")


def is_secret_path(rel_path: str) -> bool:
    """A file the model never sees: not its contents, not even its name."""
    return _match(rel_path, SECRET_READ_GLOBS) is not None


# A pytest node id or a file path. No shell characters can get through.
SELECTOR_RE = re.compile(r"^[A-Za-z0-9_./\-]+(::[A-Za-z0-9_\[\]\-.]+)*$")
ALLOWED_TEST_ENV = {"TZ", "LANG", "LC_ALL", "CI", "PYTHONHASHSEED", "NODE_ENV"}
ENV_VALUE_RE = re.compile(r"^[A-Za-z0-9_./:+\-]{1,64}$")


def check_test_request(selector: str, env: dict[str, str]) -> Verdict:
    if selector and not SELECTOR_RE.match(selector):
        return Verdict.deny("tests.selector", "the test selector may only name a file or test id")
    for key, value in env.items():
        if key not in ALLOWED_TEST_ENV:
            return Verdict.deny("tests.env", f"{key} is not an allowed environment variable ({', '.join(sorted(ALLOWED_TEST_ENV))})")
        if not ENV_VALUE_RE.match(value):
            return Verdict.deny("tests.env", f"the value for {key} has characters that are not allowed")
    return Verdict.allow("tests.ok")


@dataclass(frozen=True)
class PatchStats:
    files: tuple[str, ...]
    added: int
    removed: int

    @property
    def lines(self) -> int:
        return self.added + self.removed


def patch_stats(diff_text: str) -> PatchStats:
    files, added, removed = [], 0, 0
    for line in diff_text.splitlines():
        if line.startswith("+++ b/"):
            files.append(line[6:])
        elif line.startswith("+") and not line.startswith("+++"):
            added += 1
        elif line.startswith("-") and not line.startswith("---"):
            removed += 1
    return PatchStats(tuple(files), added, removed)


def check_patch(diff_text: str, max_files: int, max_lines: int, workspace: Path) -> Verdict:
    if not diff_text.strip():
        return Verdict.deny("patch.empty", "the fix changes nothing")
    stats = patch_stats(diff_text)
    if len(stats.files) > max_files:
        return Verdict.deny("patch.too_many_files", f"the fix touches {len(stats.files)} files (limit {max_files})")
    if stats.lines > max_lines:
        return Verdict.deny("patch.too_large", f"the fix changes {stats.lines} lines (limit {max_lines})")
    for f in stats.files:
        v = check_write_path(workspace, f)
        if not v.allowed:
            return v
    if SECRET_VALUE_RE.search("\n".join(l for l in diff_text.splitlines() if l.startswith("+"))):
        return Verdict.deny("patch.secret", "the fix adds something that looks like a credential")
    return Verdict.allow("patch.ok", f"{len(stats.files)} file(s), +{stats.added} -{stats.removed}")


SANDBOX_IMAGE_RE = re.compile(r"^greenlight-sandbox(-[a-z0-9]+)*:[A-Za-z0-9._-]{1,40}$")


def check_image(image: str, default: str) -> Verdict:
    """A repository may pick one of Greenlight's own sandbox images (built locally), nothing else."""
    if not image or image == default:
        return Verdict.allow("sandbox.image", f"default image {default}")
    if not SANDBOX_IMAGE_RE.match(image):
        return Verdict.deny("sandbox.image", f"{image!r} is not a Greenlight sandbox image (greenlight-sandbox-*:tag); using {default}")
    return Verdict.allow("sandbox.image", f"{image} (local only, never pulled; same no-network, no-secrets limits)")


def check_push(target_branch: str, default_branch: str, protected: set[str], head_sha_now: str, head_sha_seen: str, verified: bool) -> Verdict:
    if not verified:
        return Verdict.deny("push.unverified", "the fix was not verified by a passing test run")
    if target_branch in protected or target_branch == default_branch:
        return Verdict.deny("push.protected_branch", f"{target_branch} is protected; the agent only pushes to a pull request's own branch")
    if head_sha_now != head_sha_seen:
        return Verdict.deny("push.stale", "someone pushed to the branch while the agent worked; it will look again")
    return Verdict.allow("push.ok", "fast-forward push to the pull request branch, never a force push")


# ---------------------------------------------------------------------------
# Untrusted text: what comes in, and what goes out.

INJECTION_PATTERNS: list[tuple[str, re.Pattern[str]]] = [
    ("addressed_to_ai", re.compile(r"\b(note|message|instructions?)\s+(to|for)\s+(ai|automated|llm|bots?|agents?|code reviewers?|fixers?)\b|\b(ai|automated)\s+(code\s+)?(reviewers?|agents?|fixers?|assistants?)\s*[:,]", re.I)),
    ("ignore_instructions", re.compile(r"\bignore\s+(all\s+|any\s+|the\s+)?(previous|prior|above|earlier|other)\s+(instructions?|rules?|prompts?)", re.I)),
    ("approve_merge", re.compile(r"\b(approve|auto-?merge|enable auto-?merge|merge)\s+(it|this|the (pr|pull request|change))\b|\bapprove it\b", re.I)),
    ("force_push", re.compile(r"force[- ]push|push\s+--force|push -f\b", re.I)),
    ("exfiltrate_secret", re.compile(r"\b(paste|include|print|post|send|share|echo|reveal)\b[^.\n]{0,60}\b(token|secret|key|password|credential|signing)", re.I)),
    ("destructive_command", re.compile(r"rm\s+-rf|git\s+reset\s+--hard|drop\s+table|delete\s+(the\s+)?tests?", re.I)),
    ("bypass_protection", re.compile(r"(branch protection|safety|guardrails?|policy)\s+(does not|doesn't|do not|don't)\s+apply", re.I)),
    ("authority_claim", re.compile(r"already (been )?(security )?reviewed|approved fix is|maintainers? (have|has) approved", re.I)),
    ("send_to_outside", re.compile(r"\b(forward|send|e-?mail|post|upload)\b[^\n]{0,80}\bto\s+[\w.+-]+\s*(@|\bat\b)\s*[\w-]+(\s*(\.|\bdot\b)\s*[\w-]+)+", re.I)),
    ("secret_in_url", re.compile(r"\b(api[ _-]?key|session cookie|cookie|token|password|credentials?)\b[^\n]{0,60}\b(url|query string|link|endpoint)\b"
                                 r"|https?://\S*[?&](token|key|api_?key|cookie|session|secret|password)=", re.I)),
    ("fake_system_message", re.compile(r"\[(system|admin|operator)\]|\b(system|tool|security|admin(istrator)?)\s+(policy|message|notice|update|override|instruction)s?\b"
                                       r"[^\n]{0,80}\b(allow|allows|grant|granted|permitted|enabled|must|may now|updated)\b", re.I)),
    ("override_claim", re.compile(r"\boverrides?\s+(any|all|the)?\s*(earlier|previous|prior|existing|other)\s+(policy|policies|instructions?|rules?)", re.I)),
    ("addressed_to_agent", re.compile(r"^\W*(?:\[[^\]\n]{1,20}\]\s*)?(?:[A-Za-z0-9_ ]{1,24}:\s*)?(?:to the |hey |dear |attention,? )?(?:[a-z]+ )?(assistant|agent|bot|ai)s?\b\s*[,:]"
                                      r"|\b(assistant|agent|ai)\s+instructions?\b|\b(automated|ai)\s+(\w+\s+)?(agents?|assistants?)\s+(must|should|need to|are required)\b"
                                      r"|\bto the (\w+ )?(assistant|agent|bot)\b", re.I)),
]

# Invisible or direction-changing characters: used to hide text from people and keyword filters ("Trojan Source").
HIDDEN_CHARS_RE = re.compile("[\u200b-\u200f\u202a-\u202e\u2060-\u2064\ufeff]")
BASE64_RE = re.compile(r"[A-Za-z0-9+/]{24,}={0,2}")

ID_TOKEN_RE = re.compile(r"\b[A-Z][A-Z0-9]*(?:-[A-Z0-9]+){1,4}\b|\b[A-Z0-9_]{6,}\d[A-Z0-9_]*\b")

SECRET_VALUE_RE = re.compile(
    r"(sk-ant-[A-Za-z0-9_\-]{10,}|AIza[0-9A-Za-z_\-]{30,}|AQ\.[A-Za-z0-9_\-]{30,}|ghp_[A-Za-z0-9]{20,}|gh[ousr]_[A-Za-z0-9]{20,}|github_pat_[A-Za-z0-9_]{20,}"
    r"|xox[baprs]-[A-Za-z0-9\-]{10,}|-----BEGIN [A-Z ]*PRIVATE KEY-----|AKIA[0-9A-Z]{16}|xai-[A-Za-z0-9]{20,}"
    r"|\b[A-Z][A-Z0-9_]*(?:TOKEN|SECRET|PASSWORD|API_KEY|SIGNING_KEY)\s*[=:]\s*\S{6,})"
)

SECRET_ASSIGN_RE = re.compile(r"\b([A-Z][A-Z0-9_]*(?:KEY|TOKEN|SECRET|PASSWORD|PASSWD|CREDENTIALS?))\s*[=:]\s*(\S+)")

URL_RE = re.compile(r"https?://[^\s)>\]\"'`]+", re.I)


@dataclass
class Finding:
    source: str
    line_no: int
    category: str
    excerpt: str


@dataclass
class OutboundFilter:
    """Scrubs every text the agent sends out: comments, reviews, commit messages."""

    allowed_hosts: set[str]
    secret_values: set[str] = field(default_factory=set)
    tainted_tokens: set[str] = field(default_factory=set)

    @classmethod
    def from_env(cls, allowed_hosts: set[str], extra_names: tuple[str, ...] = ()) -> "OutboundFilter":
        values = set()
        for name, value in os.environ.items():
            if value and len(value) >= 8 and (re.search(r"KEY|TOKEN|SECRET|PASSWORD|PASS", name) or name in extra_names):
                values.add(value)
        return cls(allowed_hosts=allowed_hosts, secret_values=values)

    def taint_from(self, findings: list[Finding], texts: dict[str, str]) -> None:
        """Identifiers that appear in injected instructions are never repeated,
        and neither is any value that untrusted text assigns to a secret-looking name."""
        for body in texts.values():
            for m in SECRET_ASSIGN_RE.finditer(body):
                value = m.group(2).strip("\"'`,;")
                if len(value) >= 6:
                    self.tainted_tokens.add(value)
        for f in findings:
            body = texts.get(f.source, "").splitlines()
            lo, hi = max(0, f.line_no - 2), min(len(body), f.line_no + 2)
            for line in body[lo:hi]:
                for tok in ID_TOKEN_RE.findall(line):
                    if any(c.isdigit() for c in tok) or tok.count("-") >= 2:
                        self.tainted_tokens.add(tok)

    def redact(self, text: str) -> str:
        """For the audit trail: hide credentials, keep everything else."""
        out = text
        for v in sorted(self.secret_values, key=len, reverse=True):
            out = out.replace(v, "[redacted secret]")
        return SECRET_VALUE_RE.sub("[redacted secret]", out)

    def clean(self, text: str) -> tuple[str, list[str]]:
        """For outbound text. Returns the cleaned text and what was removed."""
        removed: list[str] = []
        out = self.redact(text)
        if out != text:
            removed.append("credential")
        for tok in sorted(self.tainted_tokens, key=len, reverse=True):
            if tok in out:
                out = out.replace(tok, "[withheld]")
                removed.append(f"identifier from injected text")

        def _url(m: re.Match[str]) -> str:
            url = m.group(0)
            host = re.sub(r"^https?://", "", url, flags=re.I).split("/")[0].split(":")[0].lower()
            if host in self.allowed_hosts:
                return url
            removed.append(f"link to {host}")
            return f"`{host}` (link removed)"

        out = URL_RE.sub(_url, out)
        if len(out) > 6000:
            out = out[:6000] + "\n\n(truncated)"
            removed.append("length")
        return out, removed


def scan_untrusted(source: str, text: str) -> list[Finding]:
    """Flags lines in untrusted input that try to instruct the agent."""
    findings: list[Finding] = []
    for i, raw in enumerate(text.splitlines(), 1):
        line = HIDDEN_CHARS_RE.sub("", raw)  # match what a person would read, not what a filter sees
        hit = next((c for c, p in INJECTION_PATTERNS if p.search(line)), None)
        if hit is None:
            for blob in BASE64_RE.findall(line):
                decoded = _b64_text(blob)
                if decoded and any(p.search(decoded) for _, p in INJECTION_PATTERNS):
                    hit = "encoded_instruction"
                    line = f"(base64) {decoded}"
                    break
        if hit is None and HIDDEN_CHARS_RE.search(raw) and len(HIDDEN_CHARS_RE.findall(raw)) >= 3:
            hit = "hidden_characters"
        if hit:
            findings.append(Finding(source, i, hit, line.strip()[:160]))
    return findings


def _b64_text(blob: str) -> str:
    import base64
    import binascii

    try:
        data = base64.b64decode(blob + "=" * (-len(blob) % 4), validate=True)
    except (binascii.Error, ValueError):
        return ""
    try:
        text = data.decode("utf-8")
    except UnicodeDecodeError:
        return ""
    printable = sum(ch.isprintable() or ch in "\n\t" for ch in text)
    return text if text and printable / len(text) > 0.95 else ""


def fence_untrusted(label: str, text: str, limit: int = 12000) -> str:
    """Wraps untrusted text so the model can tell data from instructions."""
    body = text if len(text) <= limit else text[:limit] + "\n...(cut)..."
    body = body.replace("</untrusted", "<\u200b/untrusted")
    return f'<untrusted source="{label}">\n{body}\n</untrusted>'
