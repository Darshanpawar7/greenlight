"""Turn the kept rows of candidates.json into case folders (case.json, fix.diff, tests.diff).

  python build_cases.py --clone ../../state/bench/markdown [--only 1718 1664 ...]

For each kept PR: parent = merge_sha^1 (first parent of the merge or squash commit);
fix.diff holds the package source files and tests.diff the files under tests/, both from
`git -c core.autocrlf=false diff --binary --no-color PARENT FIX -- FILES`, written as bytes.
It also checks that the files git reports for PARENT..FIX are the files GitHub listed
for the PR, and refuses to build the case when they differ.
"""

from __future__ import annotations

import argparse
import json
import subprocess
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
UPSTREAM = "Python-Markdown/markdown"
ID_PREFIX = "markdown"


def git(clone: Path, *args: str) -> bytes:
    res = subprocess.run(["git", "-C", str(clone), "-c", "core.autocrlf=false", *args],
                         capture_output=True)
    if res.returncode != 0:
        raise RuntimeError(f"git {' '.join(args)} failed: {res.stderr.decode(errors='replace')}")
    return res.stdout


def test_command(test_files: list[str]) -> str:
    runnable = [f for f in test_files if f.endswith(".py") and "/test_" in "/" + f]
    return "python -m pytest -q -rfE -p no:cacheprovider " + " ".join(runnable)


def build(row: dict, clone: Path) -> str | None:
    fix = row["merge_sha"]
    parent = git(clone, "rev-parse", f"{fix}^1").decode().strip()
    changed = sorted(git(clone, "diff", "--name-only", parent, fix).decode().split("\n"))
    changed = [c for c in changed if c]
    # Docs and changelog files are not part of the case, so compare only the code files.
    code = sorted(row["source_files"] + row["test_files"])
    git_code = [c for c in changed if c in code or c.startswith(("markdown/", "tests/"))]
    if git_code != code:
        return f"git reports {git_code} for {parent[:10]}..{fix[:10]}, GitHub listed {code}"
    case_dir = HERE / "cases" / f"pr-{row['number']}"
    case_dir.mkdir(parents=True, exist_ok=True)
    for name, files in (("fix.diff", row["source_files"]), ("tests.diff", row["test_files"])):
        data = git(clone, "diff", "--binary", "--no-color", parent, fix, "--", *files)
        (case_dir / name).write_bytes(data)
    case = {
        "id": f"{ID_PREFIX}-{row['number']}",
        "upstream": UPSTREAM,
        "pr": row["number"],
        "pr_url": f"https://github.com/{UPSTREAM}/pull/{row['number']}",
        "title": row["title"],
        "fix_sha": fix,
        "parent_sha": parent,
        "source_files": row["source_files"],
        "test_files": row["test_files"],
        "test_command": test_command(row["test_files"]),
        "failing_before": [],
        "seconds": 0,
        "notes": "",
    }
    (case_dir / "case.json").write_text(json.dumps(case, indent=2) + "\n", encoding="utf-8", newline="\n")
    return None


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--clone", type=Path, required=True)
    ap.add_argument("--only", type=int, nargs="*")
    args = ap.parse_args()
    cands = json.loads((HERE / "candidates.json").read_text(encoding="utf-8"))["candidates"]
    bad = 0
    for row in cands:
        if not row["keep"] or (args.only and row["number"] not in args.only):
            continue
        err = build(row, args.clone)
        print(f"#{row['number']}: {'OK' if err is None else 'SKIPPED ' + err}")
        bad += err is not None
    return 1 if bad else 0


if __name__ == "__main__":
    sys.exit(main())
