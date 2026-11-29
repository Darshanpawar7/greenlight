"""The judge tour: step order, timeouts, the kill step's resume guarantee, dry run and the start-up checks."""

import asyncio
import json
import time
from types import SimpleNamespace

import httpx
import pytest

from greenlight import cli, tour

KEYS = {"weekend-orders": "acme/shiptime#1", "holiday-window": "acme/shiptime#2", "seller-couriers": "acme/shiptime#3"}


class Resp:
    def __init__(self, data, status=200):
        self._data, self.status_code = data, status

    def json(self):
        return self._data


class FakeHttp:
    def __init__(self, state=None, unreachable=False):
        self.state = state if state is not None else {"status": "watching", "current_run": ""}
        self.unreachable = unreachable
        self.calls: list[tuple[str, str]] = []

    async def get(self, url, **kw):
        self.calls.append(("GET", url))
        if self.unreachable:
            raise httpx.ConnectError("refused")
        return Resp(self.state)

    async def post(self, url, json=None, headers=None, **kw):
        self.calls.append(("POST", url))
        assert headers == {"X-Greenlight": "1"}
        return Resp({})

    async def aclose(self):
        pass


@pytest.fixture
def settings(tmp_path):
    (tmp_path / "traces").mkdir()
    return SimpleNamespace(dashboard_url="http://dash", gitea_public_url="http://gitea", public_url="http://gitea",
                           forge="gitea", state_dir=tmp_path, traces_dir=tmp_path / "traces")


class Harness:
    """Fake opener + runs reader: every opened PR gets its run recorded `finish_after` polls later."""

    def __init__(self, finish_after=1, never=(), quiet_from=99):
        self.opened: list[str] = []
        self.runs: list[dict] = []
        self.finish_after, self.never, self.quiet_from = finish_after, set(never), quiet_from
        self.polls = 0
        self.pending: list[tuple[int, dict]] = []

    async def opener(self, settings, name, log=print):
        self.opened.append(name)
        key = KEYS[name]
        if name not in self.never and len(self.opened) < self.quiet_from:
            outcome = {"holiday-window": "fixed", "seller-couriers": "flaky"}.get(name, "fixed")
            self.pending.append((self.polls + self.finish_after, {"run_id": f"r{len(self.opened)}", "pr": key, "outcome": outcome,
                                                                    "cost_usd": 0.1, "seconds": 12.0, "trace": "t",
                                                                    "ended": 0}))
        return key

    def reader(self, settings):
        for due, run in list(self.pending):
            if self.polls >= due:
                self.runs.append({**run, "ended": time.time()})
                self.pending.remove((due, run))
        return list(self.runs)

    async def sleep(self, _s):
        self.polls += 1


def go(settings, h, http, **kw):
    lines: list[str] = []
    code = asyncio.run(tour.run_tour(settings, log=lines.append, opener=h.opener, http=http, runs_reader=h.reader,
                                     sleep=h.sleep, **kw))
    return code, "\n".join(lines)


def test_steps_run_in_order_without_kill(settings):
    h = Harness()
    code, out = go(settings, h, FakeHttp(), kill=False)
    assert code == 0
    assert h.opened == ["weekend-orders", "holiday-window", "seller-couriers"]
    assert "Summary" in out and "total" in out and "$0.300" in out
    assert "http://dash/#run=r1" in out and "http://gitea/acme/shiptime/pulls/1" in out


def test_a_timeout_is_reported_and_the_tour_continues(settings):
    h = Harness(never={"holiday-window"})
    code, out = go(settings, h, FakeHttp(), kill=False, timeout_s=4)
    assert h.opened == ["weekend-orders", "holiday-window", "seller-couriers"]
    assert "no finished run after 4 s" in out
    assert "timeout" in out
    assert code == 1


def test_an_error_outcome_is_reported_and_the_tour_continues(settings):
    h = Harness()
    real = h.opener

    async def erroring(settings, name, log=print):
        key = await real(settings, name, log=log)
        if name == "weekend-orders":
            h.pending[-1][1]["outcome"] = "error"
        return key

    lines: list[str] = []
    code = asyncio.run(tour.run_tour(settings, kill=False, log=lines.append, opener=erroring, http=FakeHttp(),
                                     runs_reader=h.reader, sleep=h.sleep))
    assert h.opened == ["weekend-orders", "holiday-window", "seller-couriers"]
    assert "ended in an error" in "\n".join(lines)
    assert code == 1


def write_trace(settings, run_id, key, with_llm=True):
    repo, _, number = key.partition("#")
    recs = [{"kind": "run.start", "data": {"repo": repo, "number": int(number)}}]
    if with_llm:
        recs.append({"kind": "llm.request", "data": {}})
    (settings.traces_dir / f"run-{run_id}.jsonl").write_text("\n".join(json.dumps(r) for r in recs) + "\n", encoding="utf-8", newline="\n")


def test_kill_step_presses_kill_then_resumes(settings):
    h = Harness(quiet_from=4)
    http = FakeHttp({"status": "watching", "current_run": "k1"})
    write_trace(settings, "k1", KEYS["weekend-orders"])
    real_post = http.post

    async def post(url, json=None, headers=None, **kw):
        r = await real_post(url, json=json, headers=headers)
        if url.endswith("/api/kill"):
            h.runs.append({"run_id": "k1", "pr": KEYS["weekend-orders"], "outcome": "killed", "cost_usd": 0.02,
                           "seconds": 5.0, "trace": "t", "ended": time.time()})
        return r

    http.post = post
    code, out = go(settings, h, http, kill=True)
    posts = [u for m, u in http.calls if m == "POST"]
    assert posts == ["http://dash/api/kill", "http://dash/api/resume"]
    assert h.opened[-1] == "weekend-orders" and len(h.opened) == 4
    assert "killed" in out and "stays pending" in out


def test_resume_is_called_even_when_waiting_for_the_kill_fails(settings):
    h = Harness()
    http = FakeHttp({"status": "watching", "current_run": "k1"})
    write_trace(settings, "k1", KEYS["weekend-orders"])
    def exploding_reader(settings):
        if h.opened and h.opened[-1] == "weekend-orders" and len(h.opened) == 4:
            raise RuntimeError("cannot read runs")
        return h.reader(settings)

    lines: list[str] = []
    with pytest.raises(RuntimeError):
        asyncio.run(tour.run_tour(settings, log=lines.append, opener=h.opener, http=http, runs_reader=exploding_reader, sleep=h.sleep))
    assert ("POST", "http://dash/api/resume") in http.calls
    assert ("POST", "http://dash/api/kill") not in http.calls


def test_kill_step_skips_the_kill_if_the_run_never_calls_the_model(settings):
    h = Harness()
    http = FakeHttp({"status": "watching", "current_run": ""})
    code, out = go(settings, h, http, kill=True, timeout_s=4)
    posts = [u for m, u in http.calls if m == "POST"]
    assert posts == ["http://dash/api/resume"]
    assert "kill switch was not pressed" in out
    assert code == 1


def test_dry_run_opens_nothing_and_calls_nothing(settings):
    h = Harness()
    http = FakeHttp()
    for kill, n in ((True, 4), (False, 3)):
        code, out = go(settings, h, http, kill=kill, dry_run=True)
        assert code == 0
        assert sum(1 for line in out.splitlines() if line.startswith("  ") and "(" in line) == n
    assert h.opened == [] and http.calls == []


def test_unreachable_dashboard_gives_a_clear_message_and_nonzero(settings):
    h = Harness()
    code, out = go(settings, h, FakeHttp(unreachable=True), kill=True)
    assert code != 0
    assert "start the watcher first" in out.lower() and "greenlight watch" in out
    assert h.opened == []


def test_killed_status_tells_the_user_to_resume(settings):
    h = Harness()
    code, out = go(settings, h, FakeHttp({"status": "killed", "current_run": ""}), kill=True)
    assert code != 0
    assert "greenlight resume" in out
    assert h.opened == []


def test_cli_registers_the_tour_command(capsys):
    assert cli.main(["tour", "--dry-run", "--no-kill"]) == 0
    out = capsys.readouterr().out
    assert "3 steps" in out and "seller-couriers" in out and "the kill switch" not in out
    assert cli.main(["tour", "--dry-run"]) == 0
    assert "4 steps" in capsys.readouterr().out
