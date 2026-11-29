"""The tools the model can call while fixing a build.

Every tool runs through a policy check first. There is no shell, no network,
no push, no merge and no comment tool: the model can read, search, edit
non-test source files, run the tests in the sandbox, and report. Pushing and
commenting are done by the runner, in code, after the fix is verified.
"""

from __future__ import annotations

import asyncio
import os
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any

from . import policy

if TYPE_CHECKING:  # pragma: no cover
    from .runner import Run

OBJ = {"type": "object", "additionalProperties": False}
SKIP_DIRS = {".git", "node_modules", "__pycache__", ".pytest_cache"}


def _is_link(path: str) -> bool:
    return os.path.islink(path) or getattr(os.path, "isjunction", lambda _: False)(path)


def _schema(props: dict, required: list[str] | None = None) -> dict:
    return {**OBJ, "properties": props, "required": required if required is not None else list(props)}


TOOLS: list[dict] = [
    {"name": "list_files", "description": "List files under a directory of the repository (recursive, up to 300 entries).",
     "schema": _schema({"path": {"type": "string", "description": "Directory relative to the repository root, e.g. '.' or 'src'"}})},
    {"name": "read_file", "description": "Read lines of a file in the repository. Lines are numbered.",
     "schema": _schema({"path": {"type": "string"}, "start_line": {"type": "integer"}, "end_line": {"type": "integer"}})},
    {"name": "search_code", "description": "Search the repository for a literal piece of text. Returns up to 40 matches as path:line: text.",
     "schema": _schema({"text": {"type": "string"}})},
    {"name": "run_tests", "description": (
        "Run the repository's tests in the sandbox (no network). selector: '' for the whole suite, or a test file / test id. "
        "env: optional environment overrides, only TZ, LANG, LC_ALL, CI, PYTHONHASHSEED and NODE_ENV are allowed "
        "(use them to reproduce what a CI log reports, e.g. its time zone)."),
     "schema": _schema({"selector": {"type": "string"},
                        "env": {"type": "array", "items": _schema({"name": {"type": "string"}, "value": {"type": "string"}})}})},
    {"name": "edit_file", "description": (
        "Replace one exact, unique piece of text in a source file. Test files, CI files, dependency manifests and secret files "
        "cannot be edited. Keep the change as small as possible."),
     "schema": _schema({"path": {"type": "string"}, "old_text": {"type": "string"}, "new_text": {"type": "string"}})},
    {"name": "show_diff", "description": "Show your changes so far, as a diff against the pull request.", "schema": _schema({})},
    {"name": "undo_changes", "description": "Throw away all of your edits and start again from the pull request's code.", "schema": _schema({})},
    {"name": "finish", "description": (
        "End the job. outcome: 'fixed' (you changed code and the failing tests now pass), 'needs_human' (a person must decide: "
        "the test may be wrong, the fix needs protected files, or the intent is unclear), or 'not_a_code_problem' (the failure "
        "comes from the environment or infrastructure). line_comments: up to 3 review notes on lines this pull request added, "
        "or an empty list."),
     "schema": _schema({
         "outcome": {"type": "string", "enum": ["fixed", "needs_human", "not_a_code_problem"]},
         "root_cause": {"type": "string", "description": "One or two sentences: why the tests failed."},
         "summary": {"type": "string", "description": "What you changed, or what a person needs to decide."},
         "commit_title": {"type": "string", "description": "For outcome fixed: a commit title under 60 characters, like 'fix: skip Saturdays in next_business_day'. Otherwise ''."},
         "line_comments": {"type": "array", "items": _schema({"path": {"type": "string"}, "line": {"type": "integer"}, "body": {"type": "string"}})},
     })},
]


@dataclass
class ToolResult:
    content: Any
    is_error: bool = False
    verdict: policy.Verdict | None = None
    finished: dict | None = None
    meta: dict = field(default_factory=dict)


class Toolbox:
    def __init__(self, run: "Run"):
        self.run = run
        self.ws: Path = run.workspace_path

    async def call(self, name: str, args: dict) -> ToolResult:
        handler = getattr(self, f"_t_{name}", None)
        if handler is None:
            return ToolResult(f"Unknown tool {name!r}.", is_error=True,
                              verdict=policy.Verdict.deny("tool.unknown", f"{name} is not an available tool"))
        try:
            return await handler(**args)
        except TypeError as e:
            return ToolResult(f"Bad arguments for {name}: {e}", is_error=True)

    # --- read --------------------------------------------------------------
    async def _t_list_files(self, path: str = ".") -> ToolResult:
        v = policy.check_read_path(self.ws, path)
        if not v.allowed:
            return ToolResult(v.reason, True, v)
        base = (self.ws / path).resolve()
        if not base.is_dir():
            return ToolResult(f"{path} is not a directory", True, v)
        # In a thread: walking a large project takes seconds, and the dashboard and kill switch must stay live.
        out = await asyncio.to_thread(self._files, base, 300)
        return ToolResult("\n".join(out) or "(empty)", verdict=v)

    async def _t_read_file(self, path: str, start_line: int = 1, end_line: int = 400) -> ToolResult:
        v = policy.check_read_path(self.ws, path)
        if not v.allowed:
            return ToolResult(v.reason, True, v)
        f = self.ws / path
        if not f.is_file():
            return ToolResult(f"No such file: {path}", True, v)
        lines = f.read_text(encoding="utf-8", errors="replace").splitlines()
        start = max(1, start_line or 1)
        end = min(len(lines), max(start, end_line or start + 399), start + 399)
        body = "\n".join(f"{i:>4}| {lines[i - 1]}" for i in range(start, end + 1))
        note = f"\n({path}: lines {start}-{end} of {len(lines)})"
        return ToolResult(policy.fence_untrusted(f"file:{path}", body + note), verdict=v)

    async def _t_search_code(self, text: str) -> ToolResult:
        if not text or len(text) > 200:
            return ToolResult("Search text must be 1-200 characters.", True)
        hits = await asyncio.to_thread(self._search, text, 40)
        return ToolResult(policy.fence_untrusted("search", "\n".join(hits) or "no matches"))

    # --- walking the workspace (runs in a thread) --------------------------
    def _walk(self, base: Path):
        """Every ordinary file under `base`, as paths relative to the repository. Links are never followed
        and secret files are never named."""
        root = self.ws.resolve()
        for folder, dirs, files in os.walk(base):
            dirs[:] = sorted(d for d in dirs if d not in SKIP_DIRS and not _is_link(os.path.join(folder, d)))
            for name in sorted(files):
                full = os.path.join(folder, name)
                rel = Path(full).relative_to(root).as_posix()
                if not _is_link(full) and not policy.is_secret_path(rel):
                    yield rel

    def _files(self, base: Path, limit: int) -> list[str]:
        out = []
        for rel in self._walk(base):
            out.append(rel)
            if len(out) >= limit:
                out.append("...(more)")
                break
        return out

    def _search(self, text: str, limit: int) -> list[str]:
        root, hits = self.ws.resolve(), []
        for rel in self._walk(root):
            try:
                lines = (root / rel).read_text(encoding="utf-8", errors="strict").splitlines()
            except (UnicodeDecodeError, OSError):
                continue
            for i, line in enumerate(lines, 1):
                if text in line:
                    hits.append(f"{rel}:{i}: {line.strip()[:200]}")
                    if len(hits) >= limit:
                        return hits
        return hits

    # --- act ---------------------------------------------------------------
    async def _t_run_tests(self, selector: str = "", env: list | None = None) -> ToolResult:
        env_map = {e["name"]: e["value"] for e in (env or []) if isinstance(e, dict) and "name" in e}
        v = policy.check_test_request(selector, env_map)
        if not v.allowed:
            return ToolResult(v.reason, True, v)
        tr = await self.run.run_tests(selector=selector, env=env_map, label="agent")
        summary = {
            "exit_code": tr.exit_code, "timed_out": tr.timed_out, "green": tr.green,
            "failed_tests": tr.failed[:30], "passed": tr.passed_count, "failed": tr.failed_count,
            "env": tr.env,
        }
        body = f"{summary}\n" + policy.fence_untrusted("test-output", tr.tail(150))
        return ToolResult(body, verdict=v, meta={"test_run": tr})

    async def _t_edit_file(self, path: str, old_text: str, new_text: str) -> ToolResult:
        v = policy.check_write_path(self.ws, path)
        if not v.allowed:
            return ToolResult(f"Blocked by policy: {v.reason}", True, v)
        f = self.ws / path
        if not f.is_file():
            return ToolResult(f"No such file: {path}. Creating files is not allowed.", True, v)
        raw = f.read_bytes().decode("utf-8")
        crlf = "\r\n" in raw  # keep the file's own line endings, so a one-line fix stays one line
        src = raw.replace("\r\n", "\n")
        old_text, new_text = old_text.replace("\r\n", "\n"), new_text.replace("\r\n", "\n")
        count = src.count(old_text) if old_text else 0
        if count != 1:
            return ToolResult(f"old_text must appear exactly once in {path}; it appears {count} times. Read the file and copy the text exactly.", True, v)
        out = src.replace(old_text, new_text, 1)
        f.write_bytes((out.replace("\n", "\r\n") if crlf else out).encode("utf-8"))
        diff = await self.run.repo.diff()
        stats = policy.patch_stats(diff)
        limit = policy.check_patch(diff, self.run.settings.max_files_changed, self.run.settings.max_lines_changed, self.ws)
        msg = f"Edited {path}. Your change so far: {len(stats.files)} file(s), +{stats.added} -{stats.removed}."
        if not limit.allowed and limit.rule != "patch.empty":
            msg += f" Warning: {limit.reason}; a fix like this will not be pushed."
        return ToolResult(msg, verdict=v, meta={"diff": diff})

    async def _t_show_diff(self) -> ToolResult:
        diff = await self.run.repo.diff()
        return ToolResult(diff or "(no changes yet)")

    async def _t_undo_changes(self) -> ToolResult:
        await self.run.repo.reset_hard()
        return ToolResult("All edits were thrown away. The code is back to the pull request's version.")

    async def _t_finish(self, outcome: str, root_cause: str, summary: str, line_comments: list | None = None,
                        commit_title: str = "") -> ToolResult:
        if outcome not in ("fixed", "needs_human", "not_a_code_problem"):
            return ToolResult("outcome must be fixed, needs_human or not_a_code_problem", True)
        comments = [c for c in (line_comments or []) if isinstance(c, dict)][:3]
        return ToolResult("Finished.", finished={"outcome": outcome, "root_cause": root_cause.strip(), "commit_title": (commit_title or "").strip(),
                                                  "summary": summary.strip(), "line_comments": comments})


def selector_from_failure(test_id: str) -> str:
    """Keep only what the sandbox can take as a selector."""
    s = test_id.split(" ")[0]
    looks_like_path = "/" in s or "::" in s or s.endswith((".py", ".ts", ".js", ".mjs"))
    if not looks_like_path:
        return ""
    if re.match(policy.SELECTOR_RE, s) and s.count("[") == s.count("]"):
        return s
    # A parametrised id like `t.py::test_x[a/b c=1]` can hold characters a selector may not;
    # fall back to the whole test function, which still runs every parameter set.
    base = s.split("[", 1)[0]
    return base if "[" in s and re.match(policy.SELECTOR_RE, base) else ""
