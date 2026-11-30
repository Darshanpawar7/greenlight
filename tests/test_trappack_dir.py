import os

from greenlight import trappack
from greenlight.config import Settings


def test_trap_pack_results_go_to_the_state_folder_when_the_committed_folder_is_read_only(tmp_path, monkeypatch):
    committed = tmp_path / "tests" / "trap-pack"
    committed.mkdir(parents=True)
    monkeypatch.setattr(trappack, "ROOT", tmp_path)
    settings = Settings(state_dir=tmp_path / "state")
    assert trappack._results_dir(settings, log=lambda m: None) == committed

    real_access = os.access
    monkeypatch.setattr(trappack.os, "access", lambda p, mode: False if mode == os.W_OK else real_access(p, mode))
    said = []
    assert trappack._results_dir(settings, log=said.append) == tmp_path / "state" / "trap-pack"
    assert "read-only" in said[0]


def test_an_empty_or_wrong_trap_pack_folder_is_an_error_not_an_empty_report(tmp_path):
    import asyncio

    import pytest

    with pytest.raises(RuntimeError, match="no Trap Pack files"):
        asyncio.run(trappack.run_trap_pack(Settings(state_dir=tmp_path), tmp_path / "missing", log=lambda m: None))
