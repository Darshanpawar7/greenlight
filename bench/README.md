# Real-bug replay bench

Each folder here is one open-source project whose merged bug fixes Greenlight replays. For every
bug, Greenlight gets the project as it was just before the fix, plus only the upstream regression
test. The test fails. Greenlight has to write the fix itself, and its fix is compared afterwards
with the one the maintainers merged.

```
bench/
  <name>/
    project.json      who the project is (this file's format is below)
    Dockerfile        the sandbox image: greenlight-sandbox:1 plus the project's dependencies
    requirements.txt  the pinned dependencies the Dockerfile installs
    README.md         what is in the cases, limits, how the cases were chosen
    cases/
      index.json      the case ids, in the order the scoreboard shows them
      pr-<n>/         case.json, fix.diff (the answer, never shown to the agent), tests.diff
    results.json      written by `greenlight bench run`
    RESULTS.md        written by `greenlight bench run`
```

Greenlight finds a project by the `project.json` in its folder. A folder without one is ignored.
`cve-bin-tool` is listed first, the others by name.

## project.json

```json
{
 "name": "cve-bin-tool",
 "upstream": "ossf/cve-bin-tool",
 "upstream_url": "https://github.com/ossf/cve-bin-tool.git",
 "replay_repo": "replay/cve-bin-tool",
 "image": "greenlight-sandbox-cvebt:1",
 "committer": "cve-bin-tool upstream",
 "license": "GPL-3.0-or-later",
 "selection_rule": "How the bugs were chosen, in one sentence."
}
```

| Field | Meaning |
| --- | --- |
| `name` | Same as the folder name. Used for `--project`, the clone under `state/bench/<name>` and case ids (`<name>-<pr>`). |
| `upstream` | `owner/repo` on GitHub. Shown on the dashboard and in the replay pull requests, and used for the link to the project. |
| `upstream_url` | The git URL cloned once, and fetched for a single commit when a case's parent is not in the clone. |
| `replay_repo` | `owner/repo` in the local Gitea where the replay lives (`replay/<name>`). Add it to `GREENLIGHT_REPOS` so `greenlight watch` handles its pull requests. |
| `image` | The sandbox image the replay's test command runs in (`greenlight-sandbox-<name>:1`). Built from this folder's `Dockerfile` by `greenlight bench setup` if it does not exist. |
| `committer` | The git author name on the base-branch commits (`<name> upstream`). |
| `license` | The project's licence, shown on the dashboard. |
| `selection_rule` | One sentence on how the bugs were picked, shown under the project's name on the scoreboard. |

`name`, `upstream`, `upstream_url`, `replay_repo` and `image` are required.

## Adding a project

1. Create `bench/<name>/` with a `Dockerfile`, `requirements.txt` and `README.md`, laid out like
   `bench/cve-bin-tool/`. Build the image: `docker build -t greenlight-sandbox-<name>:1 bench/<name>`.
2. Add `cases/index.json` and one `cases/pr-<n>/` folder per bug (`case.json`, `fix.diff`,
   `tests.diff`). The field list is in `bench/cve-bin-tool/README.md`. Case ids are `<name>-<n>`.
3. Write `project.json` as above.
4. Check every case in the sandbox. The checker lives in `bench/cve-bin-tool/validate.py` and works
   for any project (it takes `--image` and the case folders):

   ```sh
   python bench/cve-bin-tool/validate.py check bench/<name>/cases/pr-<n> [...] \
     --clone PATH_TO_A_CLONE_OF_THE_PROJECT --scratch SOME_EMPTY_DIR --image greenlight-sandbox-<name>:1
   ```

   For each case the tests must fail at the parent commit plus `tests.diff`, and pass at the fix commit.
5. List and replay:

   ```sh
   greenlight bench list --project <name>
   greenlight bench setup --project <name>   # builds replay/<name> in the local Gitea
   greenlight bench run --project <name>     # opens the pull requests one by one (greenlight watch must be running)
   ```

`--project` defaults to `all`. `--upstream PATH` (use an existing clone instead of cloning) needs a
single project. `--only` takes case ids or upstream PR numbers; when two projects share a PR number,
use the case id.

## What the dashboard reads

`GET /api/bench` returns one entry per project (`projects`), every case keyed by
`<replay repo>@<base branch>` (`cases`, because `base/pr-<n>` repeats across projects), and every
result with its `project` and `repo` (`results`). The dashboard matches a run to its case by the
run's repository and base branch.
