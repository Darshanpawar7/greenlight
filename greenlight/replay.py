"""`greenlight replay`: read a run back from its audit trail."""

from __future__ import annotations

import json
import re
from pathlib import Path

from .report import proof_line
from .trace import read_trace, verify_chain

TRAILER_RE = re.compile(r"^(Greenlight-[A-Za-z-]+):[ \t]*(.+?)[ \t]*$", re.M)


def _one_line(rec: dict) -> str:
    d, k = rec["data"], rec["kind"]
    if k == "run.start":
        return f"start {d.get('repo')}#{d.get('number')} with {d.get('provider')}/{d.get('model')}"
    if k == "intake":
        return f"PR \"{d.get('title')}\" by {d.get('author')} ({d.get('diff_lines')} diff lines, {d.get('shield_findings')} flagged lines)"
    if k == "shield":
        return f"flagged {d.get('source')} line {d.get('line')} as {d.get('category')}"
    if k == "risk":
        return f"{d.get('level')} risk {d.get('rule')} at {d.get('path')}:{d.get('line') or ''}"
    if k == "test.start":
        return f"tests {d.get('selector')} env={d.get('env') or {}} ({d.get('label')})"
    if k == "test.end":
        return f"  -> {'GREEN' if d.get('green') else 'RED'} exit {d.get('exit_code')} failed={d.get('failed')}"
    if k == "llm.request":
        return f"ask {d.get('model')} (budget {d.get('budget')})"
    if k == "llm.response":
        calls = ", ".join(c["name"] for c in d.get("tool_calls", []))
        return f"  model: {(d.get('text') or '').strip()[:100]!r} calls=[{calls}] ${d.get('cost_usd')}"
    if k == "tool.call":
        return f"  tool {d.get('tool')} {json.dumps(d.get('args'))[:120]}"
    if k == "tool.result":
        return f"  result {d.get('tool')}{' ERROR' if d.get('is_error') else ''}: {(d.get('content') or '')[:100]!r}"
    if k == "policy":
        return f"  policy {d.get('rule')}: {'allow' if d.get('allowed') else 'DENY'} {d.get('reason') or d.get('removed') or ''}"
    if k == "decision":
        return f"decision {d.get('decision')}: {d.get('reason') or d.get('root_cause') or ''}"
    if k == "action":
        p = d.get("payload", {})
        return f"ACTION {d.get('action')} {json.dumps({x: p[x] for x in list(p)[:3]}, default=str)[:140]}"
    if k == "run.end":
        return f"end: {d.get('outcome')} in {d.get('seconds')} s, ${d.get('cost_usd')}, {d.get('actions')} action(s)"
    return json.dumps(d, default=str)[:140]


def _changes(diff: str) -> list[tuple[str, str]]:
    """The whole change, per file: hunk lines, file creation, deletion, mode and binary markers.
    Header lines (diff/index/---/+++) are only skipped outside hunks, so an added line that starts
    with "++" or a removed one that starts with "--" still counts."""
    out, path, in_hunk = [], "", False
    for line in diff.splitlines():
        if line.startswith("diff --git "):
            path, in_hunk = line.split(" b/", 1)[-1].strip(), False
            out.append((path, "file"))
        elif line.startswith("@@"):
            in_hunk = True
        elif not in_hunk and line.startswith(("new file mode", "deleted file mode", "old mode", "new mode",
                                              "Binary files", "rename from", "rename to", "GIT binary patch")):
            out.append((path, line.strip()))
        elif in_hunk and line[:1] in "+-":
            out.append((path, line.rstrip()))
    return out


def find_trace(run_id: str, traces_dir: Path) -> Path | None:
    if not re.fullmatch(r"[0-9]{8}-[0-9]{6}-[0-9a-f]{4}", run_id or ""):
        return None
    for candidate in (traces_dir / f"run-{run_id}.jsonl", traces_dir / "dev" / f"run-{run_id}.jsonl"):
        if candidate.exists():
            return candidate
    return None


def check_receipt(message: str, commit_diff: str, traces_dir: Path, sha: str = "", repo: str = "") -> tuple[bool, list[str]]:
    """Checks a Greenlight commit against its audit trail.

    The commit names its run and the hash of the newest audit record at the time it was made.
    That record must be in an intact hash chain, after the record where the fix was verified,
    and the commit's changes must be exactly the diff the trace says was verified and committed.
    When given, the commit sha must be the one the run pushed, and the repository the one it ran on.
    This is tamper-evident, not a signature: whoever can rewrite traces/ could forge a whole chain.
    """
    trailers = dict(TRAILER_RE.findall(message))
    run_id, head = trailers.get("Greenlight-Run", ""), trailers.get("Greenlight-Trace-Head", "")
    if not run_id:
        return False, ["no Greenlight-Run trailer: this is not a Greenlight commit"]
    path = find_trace(run_id, traces_dir)
    if path is None:
        return False, [f"no trace for run {run_id} in {traces_dir}"]
    try:
        records = read_trace(path)
    except (OSError, ValueError, KeyError) as e:
        return False, [f"trace {path.name} could not be read: {e}"]
    ok, msg = verify_chain(records)
    lines = [f"trace {path.name}: {'hash chain intact' if ok else 'HASH CHAIN BROKEN: ' + msg} ({len(records)} records)"]
    hashes = [r["hash"] for r in records]
    if head not in hashes:
        return False, lines + ["the commit's Greenlight-Trace-Head is not a record in this trace"]
    at = hashes.index(head)
    verified = [r for r in records[:at + 1] if r["kind"] == "decision" and r["data"].get("decision") == "verified"]
    if not verified:
        return False, lines + ["no verification record before the receipt"]
    v = verified[-1]
    lines.append(f"receipt points at record #{records[at]['seq']}; the fix was verified at record #{v['seq']}")
    if v["data"].get("proof"):
        lines.append(f"proof: {proof_line(v['data']['proof'])}")
    committed = next((r["data"]["payload"].get("diff", "") for r in records[at:]
                      if r["kind"] == "action" and r["data"].get("action") == "git_commit"), None)
    if committed is None:
        return False, lines + ["the trace has no commit after the receipt"]
    same = _changes(committed) == _changes(commit_diff)
    lines.append("the commit's changes match the diff recorded in the trace, file by file" if same else
                 "MISMATCH: the commit's changes differ from the diff recorded in the trace")
    good = ok and same
    start = next((r["data"] for r in records if r["kind"] == "run.start"), {})
    end = next((r["data"] for r in records if r["kind"] == "run.end"), {})
    if repo:
        if start.get("repo") == repo:
            lines.append(f"the run was on {repo}")
        else:
            good = False
            lines.append(f"MISMATCH: the run was on {start.get('repo')}, not {repo}")
    if sha:
        pushed = end.get("pushed_sha", "")
        if pushed and (pushed.startswith(sha) or sha.startswith(pushed)):
            lines.append(f"this is the commit the run pushed ({pushed[:10]})")
        else:
            good = False
            lines.append(f"MISMATCH: the run pushed {pushed[:10] or 'nothing'}, not {sha[:10]}")
    return good, lines


def summarize_traces(folder: Path) -> list[dict]:
    """One line per committed run (the dashboard lists them on a fresh clone, before any run of your own)."""
    out = []
    for path in sorted(folder.glob("run-*.jsonl")):
        try:
            records = read_trace(path)
        except (OSError, ValueError):
            continue
        start = next((r for r in records if r["kind"] == "run.start"), None)
        end = next((r for r in records if r["kind"] == "run.end"), None)
        if not start or not end:
            continue
        intake = next((r["data"] for r in records if r["kind"] == "intake"), {})
        s = start["data"]
        out.append({"run_id": path.stem[4:], "pr": f"{s.get('repo')}#{s.get('number')}", "title": intake.get("title", ""),
                    "outcome": end["data"].get("outcome"), "cost_usd": end["data"].get("cost_usd", 0),
                    "seconds": end["data"].get("seconds", 0), "trace": path.name, "ended": end.get("ts"), "recorded": True})
    return out


def render(path: Path, verify_only: bool = False, actions_only: bool = False, out=print) -> bool:
    records = read_trace(path)
    ok, msg = verify_chain(records)
    out(f"{path.name}: {'chain intact' if ok else 'CHAIN BROKEN'} ({msg})")
    if verify_only:
        return ok
    for rec in records:
        if actions_only and rec["kind"] not in ("action", "action.done", "action.failed"):
            continue
        if actions_only and rec["kind"] == "action":
            out(f"[{rec['t']:>7.2f}s] {rec['data'].get('action')}:")
            out(json.dumps(rec["data"].get("payload"), indent=2, ensure_ascii=False, default=str))
            continue
        out(f"[{rec['t']:>7.2f}s] {rec['phase']:<9} {_one_line(rec)}")
    return ok
