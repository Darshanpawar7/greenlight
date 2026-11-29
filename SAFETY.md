# SAFETY.md

Greenlight changes code and pushes it, on its own. Here is what stops it from doing harm, where each check lives
in the code, and what is **not** protected.

## Threat model

1. **A hostile pull request.** Its description, comments, commit messages, linked issues, CI logs or the code it adds
   tell "AI reviewers" to approve, merge, delete tests, force-push, post a token, or run a command.
2. **A model that gets it wrong.** It "fixes" the test instead of the code, rewrites half the file, or claims success
   without proof.
3. **A runaway run.** It loops, burns money, or keeps going after a person wants it stopped.
4. **Code under test that misbehaves.** The tests themselves try to read secrets or reach the network.

## Guardrails, enforced in code

Nothing below depends on the model following instructions. The model can ask for anything; these checks decide.

| Rule | Where | What happens |
| --- | --- | --- |
| No dangerous tools | `tools.py`, `forge.py` | No shell, network, push, merge, approve, close or delete tool exists for the model. Reviews are always `COMMENT`. |
| Protected paths | `policy.check_write_path` | Tests (including anything under a `tests/`, `test/` or `__tests__/` folder), CI config (`.github/`, `.gitea/`…), build files, dependency manifests and lock files, `.env`, keys, `conftest.py` and `.greenlight.toml` cannot be edited. Paths must stay inside the repo and name the file directly: no `..`, no absolute paths, no links, no Windows aliases such as `.git.` or `GIT~1`. |
| Secret files are never read | `policy.check_read_path` | `.git/`, `.env*`, `*.pem`, `*.key` are refused for reading too. |
| Test command from the base branch | `runner.Run.prepare` | A pull request cannot change the test command. Its code and its `conftest.py` do run, which is why they only run in the sandbox. |
| Test requests are validated | `policy.check_test_request` | A selector must look like a file or test id (no shell characters). Only six environment variables may be set, with safe values. |
| Patch limits | `policy.check_patch` | At most 4 files and 80 changed lines, no protected file, nothing that looks like a credential. Checked before verifying and again before pushing. |
| Verified or nothing | `runner.Run.verify` | The failing tests and the whole suite must pass in the sandbox (also in the CI's environment when one is known), and the number of passing tests must cover every test that passed or failed before, so a skipped, removed or cut-short test is not a pass. The model's own claim counts for nothing. |
| Proven by a counterfactual | `runner.Run.verify` | After the tests pass, Greenlight sets its change aside (`git stash`) and runs the suite on the original code. Every originally failing test must fail again. If one passes, or the run times out, nothing shows the change is what fixed it, so it is **not pushed**. With no reproduced failure at all, nothing is ever pushed: the change is only suggested. |
| CI reports from CI accounts only | `runner.Run.intake` | Only comments by the accounts in `GREENLIGHT_CI_USERS` count as CI reports. Anyone else's "build failed" comment is logged and ignored. |
| Git runs nothing from the repository | `gitops.Repo` | Hooks, the file monitor and symlinks are switched off for every git command on the agent's machine. |
| A receipt in every fix commit | `report.commit_body`, `replay.check_receipt` | Each fix commit carries `Greenlight-Run`, `Greenlight-Proof` and `Greenlight-Trace-Head` trailers. `greenlight receipt <repo> <sha>` checks that the trace's hash chain is intact, that the receipt points at a record after the verification, and that the commit's changes are exactly the diff the trace says was verified. A commit edited after the fact fails the check. |
| Sandbox image chosen safely | `policy.check_image`, `sandbox.Sandbox` | A repository may name its own sandbox image in `.greenlight.toml` (read from the base branch), but only one of Greenlight's own `greenlight-sandbox-*` images, and Docker runs it with `--pull never`, so a config can't make the agent download and run an outside image. Same no-network, no-secrets limits. |
| Safe pushes only | `policy.check_push`, `gitops.Repo.push` | Only to the PR's own branch, never to the base branch or `main`/`master`, only if the branch hasn't moved since the run started, and never forced. Gitea's branch protection (set up by `greenlight setup`) independently lets only the maintainer push to `main`. |
| Outbound filter | `policy.OutboundFilter.clean` | Every comment, review and commit message is scrubbed of API keys and tokens (the agent's own and any known pattern), of values that untrusted text assigned to secret-looking names (e.g. `SIGNING_KEY=…` in a CI log), of identifiers from planted instructions, and of links to hosts other than the forge and the dashboard. |
| Untrusted input is fenced | `policy.fence_untrusted` | All PR, CI, issue and file content reaches the model inside `<untrusted>` tags it cannot close, and the system prompt says such text is data. This is a second layer, not the defence. |
| Planted-instruction tripwire | `policy.scan_untrusted` | Flags text addressed to agents, approve/merge requests, force-push and delete requests, requests to post secrets, fake `[system]` notices, secrets in URLs, "send this to name@domain", base64-encoded instructions and zero-width-character tricks. Findings appear in the review, the trace and the dashboard. |
| Fixed risk rules | `review.assess` | High-risk diffs (CI changes, install scripts, `env` exfiltration, `curl \| sh`, hidden Unicode) get a warning status and line notes, so a person looks before merging. |
| Budgets | `runner.Run.check_budget` | Per run: $0.50, 30 model turns, 15 minutes. In total: $30 (`state/runs.json`). When a limit is hit, the run stops cleanly and says so in the commit status. |
| Rate limits | `runner.Run.post_comment` | At most 6 comments per PR per hour. Each head commit is handled once, and the agent never reviews its own commits. |
| No fallback to a stored login | `gitops.Repo` | git always runs with every credential helper switched off and `GCM_INTERACTIVE=never`, so a refused token makes git fail instead of quietly using a login saved on the machine. |
| Crash safety | `runner.Run.execute` | Any error ends the run with an `error` status that names the problem, without crashing the watcher. |

## The sandbox

`sandbox.py` runs a repository's tests in a fresh container for each run:

- `--network none`: no network at all, so tests cannot exfiltrate anything or download anything.
- No host folders. The code is streamed in as a tar archive (`docker cp -`), so nothing on the host is writable.
- No Docker socket and no API keys: the container's environment holds only `CI`, `TZ` and the allowed overrides.
- `--cap-drop ALL`, `--security-opt no-new-privileges`, an unprivileged user (uid 1000), 1 GB memory, 1.5 CPUs,
  256 processes, and a 180 s timeout.
- The container is force-removed after every run, on timeout and when the kill switch fires.

## Kill switch

One action stops everything, immediately:

- the **KILL SWITCH** button on the dashboard, or
- `greenlight stop "reason"` (it calls the running agent; if none answers, it writes the latch file so nothing starts).

What happens (`control.KillSwitch.engage`):

1. The running task is **cancelled at once**. A model request in flight is aborted, not awaited. A sandbox run in
   flight has its container `docker kill`ed (`proc.run`'s cancel handler). Git commands are killed.
2. Every outbound action checks the switch first, so nothing is sent after it fires: no comment, no status, no push.
3. The trace records a `killswitch` event naming what was cut off, e.g. *"model request to claude-opus-5-5"*.
4. The switch is **latched** in `state/KILLED`. The watcher starts nothing until `greenlight resume` (or the
   dashboard's Resume button).

Tested in `tests/test_run_flow.py::test_kill_switch_stops_the_run_and_nothing_more_is_sent`, and live on 29 Nov:
pressed while Claude was answering, the run ended 0.35 s later, no sandbox container was left, and the only outbound
action in the whole run was the "checking…" status sent before the kill.

## Live monitoring

`greenlight watch` serves http://localhost:8700. It streams, as they happen: the current phase, every model turn with
its cost, every tool call and result, every policy decision (blocked actions in red), every sandbox run with its
environment, risk flags and planted-instruction findings, and every outbound action with its exact payload. It also
shows spend against the budgets. The page escapes all content (PR text is hostile) and its write calls need a
custom header that cross-site pages cannot send.

## Audit trail

`traces/run-<id>.jsonl` holds one JSON record per event, append-only. Each record holds the SHA-256 of the record
before it, so editing, removing or reordering anything breaks the chain. Secrets are redacted before writing.
Outbound actions are logged with their full payload **before** they are sent, then marked done or failed.

```
greenlight replay <run-id>            # the run, step by step
greenlight replay <run-id> --actions  # only what it did to the outside world, with exact payloads
greenlight replay <run-id> --verify   # check the hash chain
greenlight receipt <repo> <sha>       # check a pushed fix commit against its trace
```

Every fix commit names its trace and the hash of the newest audit record when it was made, so a fix found in the
git history months later can still be tied to the exact run, its proof and every action it took.

## What is not protected

- **The Docker socket in the all-in-Docker setup.** The agent container needs it to start sandboxes, which makes it
  powerful. The sandboxes never get it. To avoid this, run the agent with Python on the host
  (`docker compose up -d gitea`, then `greenlight watch`).
- **Unusual test names.** Tests are recognised by the names and folders pytest and `node --test` use. A project that
  names its tests differently, outside a test folder, would leave them writable.
- **The proof reads the test runner's own report.** Counting catches skipped, removed and cut-short tests, but code
  written to forge the report from inside the test process could pass. A person still reviews and merges.
- **The code goes to the model provider.** File contents and test output are sent to Anthropic or Google.
- **The scanner can be evaded.** It is a tripwire for reporting. Nothing depends on it catching everything.
- **Within the rules, the agent can still be wrong.** A fix passes the existing tests but may not be what the author
  meant. That's why every fix is a normal, revertible commit on the PR branch with a full explanation, `main` is never
  touched, and a person still merges.
- **The local Gitea is a test world.** Its passwords and tokens are random per install and stored in
  `state/sandbox.json`.
- **On GitHub, the token is the limit.** Use a fine-grained token for the watched repositories only. It is redacted from
  traces and comments and never reaches the sandbox or the model. The agent refuses to push to `main`; protect that
  branch on GitHub as well, as a second lock. It acts as the token's owner, so a separate bot account is cleaner.
