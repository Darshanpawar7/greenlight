# Python-Markdown replay cases (second set)

Eight real bug fixes from [Python-Markdown/markdown](https://github.com/Python-Markdown/markdown),
all merged between 2026-10-03 and 2026-11-27. For each one Greenlight gets the project as it was
just before the fix, plus only the regression test the maintainers added. The test fails.
Greenlight has to write the fix itself; it is then compared with the merged one.

This is the second bench set. The first is `bench/cve-bin-tool`. The project was chosen by a fixed
rule (below), not by hand.

## The selection rule (fixed before looking at any project)

1. Project order (first that qualifies wins): pallets/click, Textualize/rich, pallets/jinja, python-attrs/attrs, Python-Markdown/markdown. It must be a project the user (GitHub login Darshanpawar7) has never contributed to — check with `gh search prs --author Darshanpawar7 --repo <r>`. It qualifies if at least 10 PRs pass filters 2–3. Time-box 45 minutes of environment work per project, then move to the next; write down each skip and why.
2. Window: PRs merged into the default branch between 2025-11-29 and 2026-11-29 06:30 UTC, newest merge first; title matches `(?i)\bfix(e[sd])?\b` OR the PR has a label containing "bug".
3. The merged change (first parent to the merge commit) touches exactly one `.py` file in the package source, at least one file under `tests/`, and nothing else except changelog/docs (`CHANGES*`, `CHANGELOG*`, `docs/**`, `*.md`, `*.rst`). If fewer than 8 pass, you may widen to at most 2 source files BEFORE any validation, and must say so.
4. Validation exactly as `bench/cve-bin-tool/validate.py` does: parent + tests.diff fails offline and every `failing_before` id fails; fix_sha passes; parent + tests.diff + fix.diff equals fix_sha's files; runtime under 120 s; `--deselect` only for tests that fail offline both before and after the fix, each named in notes.
5. Take the first 8 that pass all of the above. Every PR that passed 2–3 but failed 4 is listed with its reason. No other exclusions.

Nothing was widened: 19 PRs passed filters 2-3 with exactly one source file, so the 2-file
widening was never used. No `--deselect` was needed.

## Which projects were skipped, and why

The check is the count of PRs passing filters 2-3, taken from one `gh pr list` survey per project
(300 merged PRs, which reaches back before the window in every case). The user has no PRs in any
of the five projects. A project that fails the count never reached the Docker step, so no
environment time was spent on it.

| Project | In window and bug-like, passing filter 3 | Why it was skipped |
| --- | --- | --- |
| pallets/click | 6 (also 6 with 2 source files) | Needs 10. 186 of the 300 surveyed PRs were merged into the `stable` branch, not the default branch `main`, so the rule leaves them out. Counting them too would have added about 13 more. |
| Textualize/rich | 3 (4 with 2 source files) | Needs 10. Its default branch is now `main`; older PRs still say `master`, and both were accepted. Only 35 PRs were merged in the window. |
| pallets/jinja | 0 | Newest merged PR is 2025-06-14, before the window starts. |
| python-attrs/attrs | 2 (2 with 2 source files) | Needs 10. Changelog fragments (`changelog.d/*.md`) count as changelog files. |
| Python-Markdown/markdown | 19 | Qualifies. Chosen. |

The survey files for the skipped projects are not kept here; they only decided the order above.

## Candidates

All 19 PRs that passed filters 2-3 (`prs-raw.json` -> `select.py` -> `candidates.json`), newest
merge first. `candidates.json` also holds the other 281 PRs surveyed, each with its drop reason.

| PR | Merged | Title | Source file | Test file | Filter 4 result |
| --- | --- | --- | --- | --- | --- |
| [#1718](https://github.com/Python-Markdown/markdown/pull/1718) | 2026-11-27 | Fix boolean fenced code attributes without codehilite | `markdown/extensions/fenced_code.py` | `tests/test_syntax/extensions/test_fenced_code.py` | VALID: 7 failing before, 1.0 s |
| [#1664](https://github.com/Python-Markdown/markdown/pull/1664) | 2026-11-25 | Fix quadratic time for unclosed brackets in link text | `markdown/inlinepatterns.py` | `tests/test_syntax/inline/test_links.py` | DROPPED (filter 4): parent + tests.diff passes (exit 0, 42 passed in 66 s): the test only guards against slowness, it asserts nothing that fails |
| [#1714](https://github.com/Python-Markdown/markdown/pull/1714) | 2026-11-17 | Fix toc crash on a heading with a valueless data-toc-label | `markdown/extensions/toc.py` | `tests/test_syntax/extensions/test_toc.py` | VALID: 2 failing before, 1.6 s |
| [#1706](https://github.com/Python-Markdown/markdown/pull/1706) | 2026-11-14 | Fix toc crash on a heading with a valueless id attribute | `markdown/extensions/toc.py` | `tests/test_syntax/extensions/test_toc.py` | VALID: 2 failing before, 1.7 s |
| [#1704](https://github.com/Python-Markdown/markdown/pull/1704) | 2026-11-12 | Fix quadratic processing time in the tables extension for long blocks | `markdown/extensions/tables.py` | `tests/test_syntax/extensions/test_tables.py` | DROPPED (filter 4): parent + tests.diff passes (21 passed in 1.0 s): no test fails before the fix |
| [#1660](https://github.com/Python-Markdown/markdown/pull/1660) | 2026-11-09 | Fix quadratic processing time in fenced_code preprocessor (up to ~10x faster) | `markdown/extensions/fenced_code.py` | `tests/test_syntax/extensions/test_fenced_code.py` | DROPPED (filter 4): parent + tests.diff passes (26 passed, 19 skipped in 0.2 s): no test fails before the fix |
| [#1696](https://github.com/Python-Markdown/markdown/pull/1696) | 2026-11-09 | Fix dropped text in emphasis handling | `markdown/inlinepatterns.py` | `tests/test_syntax/inline/test_emphasis.py` | VALID: 11 failing before, 1.3 s |
| [#1673](https://github.com/Python-Markdown/markdown/pull/1673) | 2026-10-26 | Fix quadratic-time id generation in toc extension | `markdown/extensions/toc.py` | `tests/test_syntax/extensions/test_toc.py` | VALID: 1 failing before, 2.1 s |
| [#1672](https://github.com/Python-Markdown/markdown/pull/1672) | 2026-10-23 | Fix quadratic-time backtracking in hash header regex | `markdown/blockprocessors.py` | `tests/test_syntax/blocks/test_headers.py` | DROPPED (filter 4): parent + tests.diff passes (77 passed, 2 skipped in 6.6 s): no test fails before the fix |
| [#1671](https://github.com/Python-Markdown/markdown/pull/1671) | 2026-10-22 | Fix TOC labels for quoted HTML angle brackets | `markdown/extensions/toc.py` | `tests/test_syntax/extensions/test_toc.py` | VALID: 3 failing before, 1.0 s |
| [#1656](https://github.com/Python-Markdown/markdown/pull/1656) | 2026-10-21 | Fix quadratic-time backtracking in attr_list attribute regex | `markdown/extensions/attr_list.py` | `tests/test_syntax/extensions/test_attr_list.py` | DROPPED (filter 4): parent + tests.diff passes (10 passed in 1.5 s): no test fails before the fix |
| [#1669](https://github.com/Python-Markdown/markdown/pull/1669) | 2026-10-21 | Fix uneven backtick handling | `markdown/inlinepatterns.py` | `tests/test_syntax/inline/test_code.py` | VALID: 1 failing before, 1.1 s |
| [#1649](https://github.com/Python-Markdown/markdown/pull/1649) | 2026-10-03 | Fix inline HTML case | `markdown/inlinepatterns.py` | `tests/test_syntax/inline/test_raw_html.py` | VALID: 1 failing before, 1.0 s |
| [#1631](https://github.com/Python-Markdown/markdown/pull/1631) | 2026-09-16 | Fix quadratic-time backtracking when a reference link has no URL | `markdown/blockprocessors.py` | `tests/test_syntax/blocks/test_reference_links.py` | DROPPED (filter 4, run after the 8 valid cases were already found): parent + tests.diff passes (5 passed in 22.5 s): no test fails before the fix |
| [#1621](https://github.com/Python-Markdown/markdown/pull/1621) | 2026-08-24 | Fix quadratic rendering time for many inline links | `markdown/treeprocessors.py` | `tests/test_apis.py` | not reached (8 valid cases were already found) |
| [#1593](https://github.com/Python-Markdown/markdown/pull/1593) | 2026-02-03 | More reliable fix for `</` | `markdown/htmlparser.py` | `tests/test_syntax/blocks/test_html_blocks.py` | not reached (8 valid cases were already found) |
| [#1592](https://github.com/Python-Markdown/markdown/pull/1592) | 2026-02-02 | Fix regression of special comments | `markdown/htmlparser.py` | `tests/test_syntax/blocks/test_html_blocks.py` | not reached (8 valid cases were already found) |
| [#1587](https://github.com/Python-Markdown/markdown/pull/1587) | 2026-01-21 | More HTML fixes | `markdown/htmlparser.py` | `tests/test_syntax/blocks/test_html_blocks.py` | not reached (8 valid cases were already found) |
| [#1579](https://github.com/Python-Markdown/markdown/pull/1579) | 2025-12-29 | Fix infinite loop when text contains multiple unclosed comments | `markdown/htmlparser.py` | `tests/test_syntax/blocks/test_html_blocks.py` | not reached (8 valid cases were already found) |

Six PRs failed filter 4 and all for the same reason. They are performance fixes ("quadratic time
..."), and their regression tests only check that the output is still right on a large input.
Before the fix the output is already right, just slow, so the test passes on the parent and there
is no failing test to hand to an agent. They are listed above instead of being hidden.

## How the cases were built

- `select.py` applies filters 2-3 to `prs-raw.json` (the raw `gh pr list` output, kept so this
  can be redone offline). Run it again and `candidates.json` comes out byte for byte the same.
- `build_cases.py` takes each kept PR: `parent = merge_commit^1`, then writes `fix.diff`
  (the package source file) and `tests.diff` (the files under `tests/`) with
  `git -c core.autocrlf=false diff --binary --no-color parent fix -- <files>`, as bytes. It
  also checks that git's list of changed code files equals the list GitHub gave for the PR.
  The clone is `state/bench/markdown` (`git clone --filter=blob:none`, gitignored).
- `validate.py` runs each case the way Greenlight's sandbox does: no network, no capabilities,
  user 1000, 1 GB, 1.5 CPUs, code copied in. See the next section for the one change from
  `bench/cve-bin-tool/validate.py`.
- Every case passed all of: parent + `tests.diff` exits non-zero and every `failing_before` id
  fails; `fix_sha` exits 0; parent + `tests.diff` + `fix.diff` equals `fix_sha`'s files byte for
  byte. All fix runs are under 3 s. The slowest "before" run is #1673 at about 43 s.

## The image

`greenlight-sandbox-markdown:1` is `greenlight-sandbox:1` (Python 3.12, pytest 8.4.2,
Pygments 2.21.0) plus `PyYAML==6.0.4`: about 1 MB more compressed, 387 MB on disk (the base image is 382 MB).
`pip check` passes. Markdown itself is not installed; each run copies the code into `/work` and
`python -m pytest` imports it from the working directory.

Build it with `docker build -t greenlight-sandbox-markdown:1 bench/markdown`.

## Honest limits

- **One metadata stub.** Markdown finds its built-in extensions (`extensions=['toc']`) through
  installed entry points. With no installed Markdown the lookup finds nothing, and every runnable test in #1718's
  module (35 of 35) failed even on the fixed code. So the image holds `Markdown-0.dist-info` with
  the `entry_points.txt` from `pyproject.toml` and a three-line `METADATA`. It contains no code;
  the modules those entries name are still imported from `/work`. A fix that adds a new built-in
  extension would not be found through it, but none of these eight does.
- **`validate.py` here is a copy with a fix.** `bench/cve-bin-tool/validate.py` can hang on
  this Windows PC: it never reads the padding at the end of the `git archive` stream, so git
  blocks on a full pipe when that padding is larger than the pipe buffer, and `wait()` never
  returns. It hung on #1673's parent. `validate.py` in this folder adds a `read()` before each
  `wait()` and a different default image. Nothing else differs (`diff` the two files to see).
  The same change has since been made to the cve-bin-tool copy.
- **pytest, not unittest.** Upstream runs `python -m unittest discover tests`. The cases run
  `python -m pytest` on the changed test module, as the first set does. The tests are
  `unittest.TestCase` classes, so both run the same code.
- **Optional test tools are missing.** `pytidylib` needs the libtidy C library, which the image
  does not have; `markdown/test_tools.py` skips HTML normalising when it cannot import it. 19
  tests in `test_fenced_code.py` need `PYGMENTS_VERSION` (set only in upstream's "pygments" tox
  job) and are skipped before and after. `coverage` is not used by the tests.
- **Only the changed test module runs.** Each case's `test_command` runs the whole test file
  that the PR touched, not the whole suite. A fix that breaks another module would not be seen.
- **Bias.** The rule drops performance-only fixes (6 of the 14 candidates that were run) because their tests
  do not fail. What is left is mostly correctness bugs in `toc`, inline patterns and fenced
  code. Two source files (`toc.py` four times, `inlinepatterns.py` three times) account for 7 of 8.
- **All eight are recent.** Newest-first order and a burst of fixes in October-November 2026
  mean the cases were merged between 2026-10-03 and 2026-11-27.
- **Survey date.** `prs-raw.json` was taken on 2026-11-29. `files` is what GitHub reports
  for the PR; `build_cases.py` checks it against git.

## Licence

Python-Markdown is BSD-3-Clause (Copyright 2007-2023 The Python Markdown Project, Copyright
2004, 2005, 2006 Yuri Takhteyev, Copyright 2004 Manfred Stienstra). The `fix.diff` and
`tests.diff` files are excerpts of that project kept as test data under its licence; the licence
text is in the upstream repository's `LICENSE.md`. The files in this folder that are not
upstream excerpts (`select.py`, `build_cases.py`, `validate.py`, the Dockerfile and this README)
belong to Greenlight.
