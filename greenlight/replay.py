"""`greenlight replay`: read a run back from its audit trail."""

from __future__ import annotations

import json
from pathlib import Path

from .trace import read_trace, verify_chain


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
