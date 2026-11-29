"""The model's file tools: nothing secret comes back, and the agent (dashboard, kill switch) never freezes."""

import asyncio
import time
import types
from pathlib import Path

import pytest

from greenlight.tools import Toolbox


def workspace(tmp_path):
    ws = tmp_path / "repo"
    (ws / "src").mkdir(parents=True)
    (ws / "src" / "a.py").write_text("needle = 1\n", encoding="utf-8")
    (ws / ".env").write_text("needle=secret\n", encoding="utf-8")
    (ws / "id_rsa").write_text("needle\n", encoding="utf-8")
    (ws / ".git").mkdir()
    (ws / ".git" / "config").write_text("needle\n", encoding="utf-8")
    outside = tmp_path / "outside.txt"
    outside.write_text("needle\n", encoding="utf-8")
    try:
        (ws / "linked.txt").symlink_to(outside)
    except OSError:
        pass  # Windows without the symlink privilege
    return ws


def call(ws, name, **args):
    box = Toolbox(types.SimpleNamespace(workspace_path=ws))
    return asyncio.run(box.call(name, args))


def test_search_returns_only_ordinary_files(tmp_path):
    out = call(workspace(tmp_path), "search_code", text="needle").content
    assert "src/a.py:1" in out
    for hidden in (".env", "id_rsa", ".git/config", "linked.txt"):
        assert hidden not in out, hidden


def test_listing_leaves_secrets_and_links_out(tmp_path):
    out = call(workspace(tmp_path), "list_files", path=".").content
    assert "src/a.py" in out
    for hidden in (".env", "id_rsa", ".git/config", "linked.txt"):
        assert hidden not in out, hidden


@pytest.mark.parametrize("name, args", [("search_code", {"text": "needle"}), ("list_files", {"path": "."})])
def test_a_slow_walk_does_not_freeze_the_agent(tmp_path, monkeypatch, name, args):
    ws = workspace(tmp_path)
    real_read, real_walk = Path.read_text, __import__("os").walk

    def slow_read(self, *a, **k):
        time.sleep(0.3)
        return real_read(self, *a, **k)

    def slow_walk(*a, **k):
        time.sleep(0.3)
        return real_walk(*a, **k)

    monkeypatch.setattr(Path, "read_text", slow_read)
    monkeypatch.setattr("os.walk", slow_walk)

    async def main():
        worst, last = [0.0], [time.perf_counter()]

        async def ticker():
            while True:
                await asyncio.sleep(0.01)
                now = time.perf_counter()
                worst[0], last[0] = max(worst[0], now - last[0]), now

        task = asyncio.create_task(ticker())
        await asyncio.sleep(0.05)
        box = Toolbox(types.SimpleNamespace(workspace_path=ws))
        await box.call(name, args)
        await asyncio.sleep(0.05)
        task.cancel()
        return worst[0]

    assert asyncio.run(main()) < 0.2
