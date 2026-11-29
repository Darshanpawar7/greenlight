"""The real-bug replay bench: several projects, one scoreboard."""

import argparse
import asyncio
import json
import shutil
from pathlib import Path

import pytest

from greenlight import bench, cli

REAL_BENCH = Path(__file__).resolve().parents[1] / "bench"
DIFF = "--- a/mod.py\n+++ b/mod.py\n@@ -1 +1 @@\n-x = 1\n+x = 2\n"


@pytest.fixture
def real_bench(monkeypatch):
    monkeypatch.setattr(bench, "BENCH", REAL_BENCH)
    return REAL_BENCH


def make_project(root: Path, name: str, upstream: str, prs: list[int], image: str = "") -> Path:
    """A minimal project folder with the same layout as bench/cve-bin-tool."""
    folder = root / name
    (folder / "cases").mkdir(parents=True)
    spec = {"name": name, "upstream": upstream, "upstream_url": f"https://github.com/{upstream}.git",
            "replay_repo": f"replay/{name}", "image": image or f"greenlight-sandbox-{name}:1",
            "committer": f"{name} upstream", "license": "MIT", "selection_rule": f"rule of {name}"}
    (folder / "project.json").write_text(json.dumps(spec), encoding="utf-8", newline="\n")
    (folder / "cases" / "index.json").write_text(json.dumps([f"{name}-{n}" for n in prs]), encoding="utf-8", newline="\n")
    for n in prs:
        case = folder / "cases" / f"pr-{n}"
        case.mkdir()
        (case / "case.json").write_text(json.dumps({
            "id": f"{name}-{n}", "pr": n, "pr_url": f"https://github.com/{upstream}/pull/{n}", "title": f"fix {name} {n}",
            "fix_sha": "f" * 40, "parent_sha": "a" * 40, "test_command": f"pytest test_{name}.py",
            "test_files": [f"test_{name}.py"], "failing_before": ["test_x"]}), encoding="utf-8", newline="\n")
        (case / "fix.diff").write_text(DIFF, encoding="utf-8", newline="\n")
        (case / "tests.diff").write_text(DIFF, encoding="utf-8", newline="\n")
    return folder


@pytest.fixture
def two_projects(tmp_path, monkeypatch):
    root = tmp_path / "bench"
    make_project(root, "cve-bin-tool", "ossf/cve-bin-tool", [6171], image="greenlight-sandbox-cvebt:1")
    make_project(root, "other", "acme/other", [6171, 7])
    monkeypatch.setattr(bench, "BENCH", root)
    return root


# ------------------------------------------------------------------ the committed cve-bin-tool bench
def test_render_markdown_matches_the_committed_results_file(real_bench):
    folder = real_bench / "cve-bin-tool"
    results = json.loads((folder / "results.json").read_text(encoding="utf-8"))["results"]
    committed = (folder / "RESULTS.md").read_bytes().decode("utf-8")
    assert bench.render_markdown(results, bench.get_project("cve-bin-tool")) == committed


def test_load_projects_finds_cve_bin_tool(real_bench):
    first = bench.load_projects()[0]
    assert (first.name, first.upstream, first.replay_repo) == ("cve-bin-tool", "ossf/cve-bin-tool", "replay/cve-bin-tool")
    assert first.image == "greenlight-sandbox-cvebt:1"
    assert first.upstream_url == "https://github.com/ossf/cve-bin-tool.git"
    assert first.committer == "cve-bin-tool upstream" and first.license == "GPL-3.0-or-later"
    assert len(bench.load_cases(first)) == 9


def test_payload_is_keyed_by_replay_repo_and_base_branch(real_bench):
    payload = bench.dashboard_payload()
    assert "replay/cve-bin-tool@base/pr-6171" in payload["cases"]
    assert [p["name"] for p in payload["projects"]][0] == "cve-bin-tool"
    project = payload["projects"][0]
    assert set(project) >= {"name", "upstream", "repo", "license", "selection_rule", "cases", "results"}
    assert "base/pr-6171" in project["cases"]
    assert any(r["project"] == "cve-bin-tool" for r in payload["results"])
    for proj in payload["projects"]:  # every result stays tagged with its own project and replay repo
        assert all(r["project"] == proj["name"] and r["repo"] == proj["repo"] for r in proj["results"])
    assert payload["results"] == [r for proj in payload["projects"] for r in proj["results"]]
    assert not any("greenlight_diff" in r or "upstream_diff" in r for r in payload["results"])
    assert payload["cases"]["replay/cve-bin-tool@base/pr-6171"]["upstream"] == "ossf/cve-bin-tool"


# ------------------------------------------------------------------ several projects
def test_two_projects_with_the_same_pr_number_do_not_clash(two_projects):
    payload = bench.dashboard_payload()
    assert [p["name"] for p in payload["projects"]] == ["cve-bin-tool", "other"]
    assert {"replay/cve-bin-tool@base/pr-6171", "replay/other@base/pr-6171", "replay/other@base/pr-7"} == set(payload["cases"])
    assert payload["cases"]["replay/cve-bin-tool@base/pr-6171"]["upstream"] == "ossf/cve-bin-tool"
    assert payload["cases"]["replay/other@base/pr-6171"]["upstream"] == "acme/other"
    assert payload["cases"]["replay/other@base/pr-6171"]["id"] == "other-6171"


def test_case_for_branch_needs_the_repo(two_projects):
    assert bench.case_for_branch("replay/other", "base/pr-6171").id == "other-6171"
    assert bench.case_for_branch("replay/cve-bin-tool", "base/pr-6171").id == "cve-bin-tool-6171"
    assert bench.case_for_branch("replay/other", "base/pr-9") is None
    assert bench.case_for_branch("someone/else", "base/pr-6171") is None


def test_config_uses_the_projects_image(two_projects):
    other = bench.get_project("other")
    case = bench.load_cases(other)[0]
    config = bench._config(case, other)
    assert 'image = "greenlight-sandbox-other:1"' in config and 'command = "pytest test_other.py"' in config
    assert 'image = "greenlight-sandbox-cvebt:1"' in bench._config(bench.load_cases("cve-bin-tool")[0])


def test_write_results_names_the_project(two_projects):
    other = bench.get_project("other")
    result = {"id": "other-7", "pr": 7, "pr_url": "https://github.com/acme/other/pull/7", "title": "fix other 7", "run_id": "r1",
              "outcome": "fixed", "seconds": 3.0, "cost_usd": 0.01, "turns": 2, "compare": None, "proof": None}
    path = bench.write_results([result], other)
    assert json.loads(path.read_text(encoding="utf-8"))["project"] == "acme/other"
    assert (other.folder / "RESULTS.md").read_text(encoding="utf-8").startswith("# Real-bug replays: acme/other\n")
    assert not (two_projects / "cve-bin-tool" / "results.json").exists()


def test_unknown_project_and_incomplete_project_json_are_reported(two_projects):
    with pytest.raises(RuntimeError, match="unknown bench project 'nope'.*cve-bin-tool, other"):
        bench.get_project("nope")
    (two_projects / "other" / "project.json").write_text(json.dumps({"name": "other"}), encoding="utf-8", newline="\n")
    with pytest.raises(ValueError, match="missing upstream"):
        bench.load_projects()


def test_projects_without_a_project_json_are_ignored(two_projects):
    shutil.copytree(two_projects / "other", two_projects / "stray")
    (two_projects / "stray" / "project.json").unlink()
    assert [p.name for p in bench.load_projects()] == ["cve-bin-tool", "other"]


# ------------------------------------------------------------------ the command line
def _bench_cmd(action: str, **kw) -> int:
    args = argparse.Namespace(action=action, project=kw.pop("project", "all"), upstream=kw.pop("upstream", None), reset=False, only=None)
    return asyncio.run(cli._cmd_bench(args, None))


def test_bench_list_prints_the_nine_cve_bin_tool_cases(real_bench, capsys):
    assert _bench_cmd("list", project="cve-bin-tool") == 0
    lines = capsys.readouterr().out.strip().splitlines()
    assert len(lines) == 9 and lines[0].startswith("cve-bin-tool-6171: ")


def test_bench_list_covers_every_project_or_just_one(two_projects, capsys):
    _bench_cmd("list")
    assert len(capsys.readouterr().out.strip().splitlines()) == 3
    _bench_cmd("list", project="other")
    out = capsys.readouterr().out
    assert "other-7" in out and "cve-bin-tool" not in out


def test_upstream_clone_needs_a_single_project(two_projects):
    with pytest.raises(RuntimeError, match="--project"):
        _bench_cmd("setup", upstream="somewhere")
    with pytest.raises(RuntimeError, match="unknown bench project"):
        _bench_cmd("list", project="nope")
