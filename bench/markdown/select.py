"""Apply the fixed selection rule (filters 2 and 3) to prs-raw.json.

  python select.py [--max-source N]

Reads prs-raw.json next to this file and writes candidates.json: every PR in the
survey with a keep/drop decision and the reason. No clock, no network, no
randomness: the same prs-raw.json always gives a byte-identical candidates.json.

Filter 2 (window and bug-fix signal):
  merged into the default branch between WINDOW_START and WINDOW_END (UTC), and
  the title matches (?i)\\bfix(e[sd])?\\b or a label contains "bug".
Filter 3 (shape of the change):
  exactly MAX_SOURCE (default 1) .py file in the package source, at least one file
  under tests/, and nothing else except changelog / docs files.
Filter 4 (offline validation) is done by validate.py, not here.
"""

from __future__ import annotations

import argparse
import json
import re
from pathlib import Path

HERE = Path(__file__).resolve().parent
DEFAULT_BRANCH = "master"
WINDOW_START = "2025-11-29T00:00:00Z"
WINDOW_END = "2026-11-29T06:30:00Z"
FIX_TITLE = re.compile(r"(?i)\bfix(e[sd])?\b")
SOURCE_PREFIX = "markdown/"
TEST_PREFIX = "tests/"
DOC_FILE = re.compile(r"(?i)^(CHANGES|CHANGELOG)[^/]*$|^docs/|\.md$|\.rst$")


def classify(path: str) -> str:
    if path.startswith(SOURCE_PREFIX) and path.endswith(".py"):
        return "source"
    if path.startswith(TEST_PREFIX):
        return "test"
    if DOC_FILE.search(path):
        return "doc"
    return "other"


def decide(pr: dict, max_source: int) -> dict:
    labels = [lb["name"] for lb in pr.get("labels", [])]
    files = sorted(f["path"] for f in pr.get("files", []))
    kinds = {p: classify(p) for p in files}
    source = [p for p in files if kinds[p] == "source"]
    tests = [p for p in files if kinds[p] == "test"]
    other = [p for p in files if kinds[p] == "other"]
    title = pr["title"]
    merged = pr.get("mergedAt") or ""
    fix_by_title = bool(FIX_TITLE.search(title))
    fix_by_label = any("bug" in lb.lower() for lb in labels)
    row = {
        "number": pr["number"],
        "title": title,
        "mergedAt": merged,
        "merge_sha": (pr.get("mergeCommit") or {}).get("oid"),
        "labels": labels,
        "source_files": source,
        "test_files": tests,
        "other_files": other,
        "keep": False,
        "reason": "",
    }
    if pr.get("baseRefName") != DEFAULT_BRANCH:
        row["reason"] = f"filter 2: merged into {pr.get('baseRefName')}, not {DEFAULT_BRANCH}"
    elif not (WINDOW_START <= merged <= WINDOW_END):
        row["reason"] = "filter 2: merged outside the window"
    elif not (fix_by_title or fix_by_label):
        row["reason"] = "filter 2: title has no fix/fixes/fixed and no bug label"
    elif not source:
        row["reason"] = "filter 3: no package source .py file"
    elif len(source) > max_source:
        row["reason"] = f"filter 3: {len(source)} package source .py files (limit {max_source})"
    elif not tests:
        row["reason"] = "filter 3: no file under tests/"
    elif other:
        row["reason"] = "filter 3: touches other files: " + ", ".join(other)
    else:
        row["keep"] = True
        row["reason"] = ("filter 2-3 pass: " + ("title" if fix_by_title else "bug label")
                         + f", {len(source)} source file(s), {len(tests)} test file(s)")
    return row


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--max-source", type=int, default=1)
    args = ap.parse_args()
    raw = json.loads((HERE / "prs-raw.json").read_text(encoding="utf-8"))
    rows = [decide(pr, args.max_source) for pr in raw]
    rows.sort(key=lambda r: (r["mergedAt"], r["number"]), reverse=True)
    out = {
        "rule": {
            "default_branch": DEFAULT_BRANCH,
            "window": [WINDOW_START, WINDOW_END],
            "title_regex": FIX_TITLE.pattern,
            "source_prefix": SOURCE_PREFIX,
            "max_source_files": args.max_source,
        },
        "total_prs_surveyed": len(rows),
        "kept": sum(r["keep"] for r in rows),
        "candidates": rows,
    }
    (HERE / "candidates.json").write_text(json.dumps(out, indent=2, sort_keys=True) + "\n",
                                          encoding="utf-8", newline="\n")
    print(f"{out['kept']} kept of {len(rows)} surveyed")


if __name__ == "__main__":
    main()
