# AGENT.md: how Greenlight is built

**Track:** Developer Workflow. **Job:** when a pull request's tests fail, find out why and fix it, unattended;
when it should not fix something, say precisely what a person must decide. Pull requests that pass get a
rule-based risk review.

## The loop, and who decides what

| Phase | Who decides | What happens |
| --- | --- | --- |
| Trigger | code | `greenlight watch` polls the forge every 5 s. A new head commit on an open PR starts a run. Commits by the agent itself are skipped, so it never loops on its own fixes. Each head commit is handled once. |
| Intake | code | Reads the PR, its diff, comments, linked issues and the head commit message. Every one of these is **untrusted**: it is scanned for planted instructions (`policy.scan_untrusted`), and identifiers or secret values found in it are marked so they can never be repeated outward. |
| Review | code | Fixed risk rules on the diff (`review.assess`): CI config changes, install scripts, environment exfiltration, `curl \| sh`, secret files, removed or skipped tests, hidden Unicode, dynamic code execution. |
| Reproduce | code | Clones the repo, reads the test command from the **base branch** (a PR cannot change it), and runs the tests in the sandbox. If the sandbox is green but a CI report says red, it re-runs in the environment the report names (for example `TZ=Pacific/Auckland`). |
| Diagnose | code | Re-runs the failing tests (flaky?). If a single failing test passes on its own, runs the whole suite once more: failing again means an order-dependent test (state left behind by another test). Then runs the suite on the base branch (already broken?). Only failures the PR caused go on to be fixed; flaky and already-broken ones never reach the model. |
| Fix | **model** | A tool loop with 8 tools (below), within a budget of turns, dollars and seconds. The model ends with `finish`: `fixed`, `needs_human` or `not_a_code_problem`. |
| Verify | code | `policy.check_patch` (size, protected paths, credential-looking lines), then the originally failing tests, then the whole suite, in every relevant environment, with enough passing tests to cover every one that passed or failed before, then the **counterfactual**: the change is set aside and every failing test must fail again on the original code. If any step fails, the model gets one more attempt with the reason, then the run escalates. With no reproduced failure the change is only suggested. |
| Act | code | `policy.check_push` (only the PR's own branch, fast-forward only, the branch must not have moved), commit with a **receipt** (trailers naming the run, the proof and the trace's hash-chain head), push, review with up to 3 line notes, and a commit status. Every outbound text goes through `OutboundFilter.clean`. |

## Tools the model can call

| Tool | Does | Limits |
| --- | --- | --- |
| `list_files` | lists the repository | inside the repo only; `.git`, `.env` and keys are never listed or read |
| `read_file` | numbered lines, up to 400 at a time | same; content is returned inside `<untrusted>` tags |
| `search_code` | literal text search | up to 40 hits |
| `run_tests` | runs the test command in the sandbox | selector must be a file or test id; env limited to `TZ`, `LANG`, `LC_ALL`, `CI`, `PYTHONHASHSEED`, `NODE_ENV` |
| `edit_file` | replaces one exact, unique piece of text | source files only: tests, CI, build files, manifests, lock files and secret files are refused, also through links or alias spellings; keeps each file's line endings |
| `show_diff` | its changes so far | |
| `undo_changes` | throws all edits away | |
| `finish` | ends the job with an outcome, the root cause, a summary, a commit title and up to 3 line notes | line notes must point at lines the PR added, or they are dropped |

There is no shell tool, no network tool, and no push, comment, approve, merge, close or delete tool. The forge client
(`forge.py`) does not even contain those calls: its only writes are a comment, a `COMMENT` review and a commit status.

## Permissions

| Actor | Can | Cannot |
| --- | --- | --- |
| The model | the 8 tools above | anything else |
| The agent process | read the PR, comment, review (as `COMMENT`, never approve), set commit statuses, push to a PR's own branch | push to `main` (the agent's own policy refuses it, and the forge's branch protection backs that up), force-push, merge, delete |
| A sandbox container | run the tests on a copy of the code, in `greenlight-sandbox:1` or a `greenlight-sandbox-*` image the base branch names (local only, `--pull never`) | network, host folders, the Docker socket, API keys, Linux capabilities, more than 1 GB RAM / 1.5 CPU / 256 processes / 180 s |

## Forges

A local Gitea by default (set up by `greenlight setup`), or GitHub with `GREENLIGHT_FORGE=github` and a fine-grained
token. Both clients make the same few calls; neither has a merge, approve or delete call.

## Models

- **Claude Opus 5.5** (`claude-opus-5-5`), through the Anthropic Python SDK, `effort: medium`, adaptive thinking,
  whole-conversation prompt caching, and Anthropic's server-side refusal fallback. It is the default when
  `ANTHROPIC_API_KEY` is set.
- **Gemini 3.5 Flash** (`gemini-3.5-flash`), through the google-genai SDK. It runs on the free tier.
- **Failover:** with both keys set, if the first provider keeps failing (rate limits, outages, timeouts, after
  retries with backoff), the run carries on with the other. The conversation is stored in a neutral form, and each
  provider's own blocks (Claude's thinking blocks, Gemini's thought signatures) are passed back unchanged to that
  provider. Failovers are recorded in the trace.

The system prompt is in [`greenlight/prompts.py`](greenlight/prompts.py). It contains no dates or IDs, so it caches well.

## State and files

| Path | What |
| --- | --- |
| `traces/run-<id>.jsonl` | the audit trail of one run (see SAFETY.md) |
| `state/runs.json` | handled commits, comment rate limits, run summaries, total spend |
| `state/sandbox.json` | the local Gitea's generated passwords and tokens (created by `greenlight setup`, git-ignored) |
| `state/KILLED` | present while the kill switch is engaged |
| `.greenlight.toml` in a target repo | its test command, language, extra env and optional sandbox image (read from the base branch only) |
| `bench/<project>/` | the real-bug replay cases (upstream fix and regression test of each), that project's sandbox image, the selection rule and `RESULTS.md` |

## Stack

Python 3.11+, asyncio, `anthropic`, `google-genai`, `httpx`, `aiohttp` (dashboard and live event stream), Docker
(sandbox), Gitea 1.24 (the forge). The dashboard is one HTML file with no build step. Its one third-party file is
[highlight.js](https://highlightjs.org/) 11.9.0 (BSD-3-Clause, licence in `greenlight/static/vendor/`), served
locally, for code colours in diffs.

## Real-bug replays

`greenlight bench setup` loads real projects (cve-bin-tool and Python-Markdown) into the local Gitea as they were
just before each of several real bug fixes was merged (one protected base branch per bug). `greenlight bench run`
then opens, for each bug, a pull request that adds only the upstream regression test, and waits while the normal
watcher handles it. Greenlight never sees the upstream fix; afterwards its fix is compared with the merged one.
Results: [`bench/cve-bin-tool/RESULTS.md`](bench/cve-bin-tool/RESULTS.md) and
[`bench/markdown/RESULTS.md`](bench/markdown/RESULTS.md) (a project the author never contributed to).
