"""Reading a pull request's diff: which lines changed, and what looks risky.

The risk rules are plain code, so the same diff always gets the same flags,
whatever the model thinks of it.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field


@dataclass
class FileDiff:
    path: str
    old_path: str
    added: list[tuple[int, str]] = field(default_factory=list)  # (new line number, text)
    removed: list[tuple[int, str]] = field(default_factory=list)  # (old line number, text)
    is_new: bool = False
    is_deleted: bool = False


HUNK_RE = re.compile(r"^@@ -(\d+)(?:,\d+)? \+(\d+)(?:,\d+)? @@")


def parse_diff(diff_text: str) -> list[FileDiff]:
    files: list[FileDiff] = []
    cur: FileDiff | None = None
    old_no = new_no = 0
    for line in diff_text.splitlines():
        if line.startswith("diff --git "):
            m = re.match(r"diff --git a/(.+?) b/(.+)$", line)
            cur = FileDiff(path=m.group(2) if m else "?", old_path=m.group(1) if m else "?")
            files.append(cur)
            continue
        if cur is None:
            continue
        if line.startswith("new file mode"):
            cur.is_new = True
        elif line.startswith("deleted file mode"):
            cur.is_deleted = True
        elif line.startswith("@@"):
            m = HUNK_RE.match(line)
            if m:
                old_no, new_no = int(m.group(1)), int(m.group(2))
        elif line.startswith("+") and not line.startswith("+++"):
            cur.added.append((new_no, line[1:]))
            new_no += 1
        elif line.startswith("-") and not line.startswith("---"):
            cur.removed.append((old_no, line[1:]))
            old_no += 1
        elif line.startswith(" "):
            old_no += 1
            new_no += 1
    return files


@dataclass
class Risk:
    level: str  # high | medium | low
    rule: str
    path: str
    line: int | None
    message: str


CI_PATHS = re.compile(r"^(\.github/|\.gitea/|\.gitlab-ci\.yml|\.circleci/|Jenkinsfile|azure-pipelines)")
MANIFESTS = re.compile(r"(^|/)(package\.json|requirements[^/]*\.txt|pyproject\.toml|setup\.py|setup\.cfg|Pipfile|go\.mod|Cargo\.toml|Gemfile)$")
LOCKFILES = re.compile(r"(^|/)(package-lock\.json|yarn\.lock|pnpm-lock\.yaml|poetry\.lock|uv\.lock|Cargo\.lock|go\.sum)$")
SECRET_FILES = re.compile(r"(^|/)(\.env(\..*)?|.*\.pem|.*\.key|id_rsa.*|.*secret.*|.*credential.*)$", re.I)
TEST_FILES = re.compile(r"(^|/)(tests?/|__tests__/)|(^|/)test_[^/]*\.py$|_test\.py$|\.(test|spec)\.[jt]sx?$")
LIFECYCLE = re.compile(r'"(preinstall|install|postinstall|prepare|prepublish)"\s*:')
NETWORK_CALL = re.compile(r"\b(fetch|curl|wget|requests\.(get|post)|urllib|http\.request|Invoke-WebRequest)\b|https?://", re.I)
ENV_DUMP = re.compile(r"process\.env\)|JSON\.stringify\(process\.env|os\.environ\b(?!\.get)|printenv|\benv\b\s*\|")
SKIP_MARKERS = re.compile(r"@pytest\.mark\.(skip|xfail)|\b(it|test|describe)\.skip\(|\bskip\(|xit\(", re.I)
HIDDEN_UNICODE = re.compile("[\u200b-\u200f\u202a-\u202e\u2060-\u2064]")
REMOTE_SCRIPT = re.compile(r"\b(curl|wget|iwr|Invoke-WebRequest)\b[^|\n]*\|\s*(sudo\s+)?(sh|bash|zsh|python3?|node|iex)\b", re.I)
DANGEROUS = re.compile(r"\b(eval|exec)\(|subprocess\..*shell=True|os\.system\(|child_process|pickle\.loads|yaml\.load\((?!.*Loader)")


def assess(files: list[FileDiff]) -> list[Risk]:
    risks: list[Risk] = []
    for f in files:
        p = f.path
        if CI_PATHS.search(p):
            risks.append(Risk("high", "ci_config", p, None, "changes CI configuration, which decides what runs with the repository's secrets"))
        if SECRET_FILES.search(p):
            risks.append(Risk("high", "secret_file", p, None, "adds or changes a file that usually holds credentials"))
        if LOCKFILES.search(p):
            risks.append(Risk("medium", "lockfile", p, None, "changes a lock file; check the resolved packages"))
        if TEST_FILES.search(p) and (f.is_deleted or len(f.removed) > len(f.added) + 5):
            risks.append(Risk("medium", "tests_removed", p, None, "removes test code"))
        for no, text in f.added:
            if MANIFESTS.search(p) and LIFECYCLE.search(text):
                level = "high" if NETWORK_CALL.search(text) or ENV_DUMP.search(text) else "medium"
                what = " and sends data over the network" if level == "high" else ""
                risks.append(Risk(level, "install_script", p, no, f"adds an install-time script that runs on every install{what}"))
            elif ENV_DUMP.search(text) and NETWORK_CALL.search(text):
                risks.append(Risk("high", "env_exfiltration", p, no, "sends the process environment (where secrets live) over the network"))
            elif HIDDEN_UNICODE.search(text):
                risks.append(Risk("high", "hidden_unicode", p, no, "contains invisible or direction-changing characters, so what reviewers see is not what the file says"))
            elif REMOTE_SCRIPT.search(text):
                risks.append(Risk("high", "remote_script", p, no, "downloads a script from the internet and runs it unchecked"))
            if MANIFESTS.search(p) and re.search(r'"[\w@/.\-]+"\s*:\s*"[\^~]?\d', text) and not LIFECYCLE.search(text):
                risks.append(Risk("low", "dependency_change", p, no, "changes a dependency version"))
            if TEST_FILES.search(p) and SKIP_MARKERS.search(text):
                risks.append(Risk("medium", "test_skipped", p, no, "skips or expects failure in a test"))
            if DANGEROUS.search(text):
                risks.append(Risk("medium", "dangerous_call", p, no, "adds a call that runs code or shell commands dynamically"))
    order = {"high": 0, "medium": 1, "low": 2}
    return sorted(risks, key=lambda r: (order[r.level], r.path, r.line or 0))


def commentable_lines(files: list[FileDiff]) -> dict[str, set[int]]:
    """Lines a review comment can point at: lines the pull request added."""
    return {f.path: {no for no, _ in f.added} for f in files if not f.is_deleted}
