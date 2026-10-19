"""Integrity, snapshot and auto-recovery tests for AgentGraphStore.

The service previously died with an uncatchable Kuzu SIGSEGV (NodeTable::lookupPK)
when a database was left unsafe by an unclean shutdown. These tests pin the
recovery story: verify out-of-process, quarantine the bad file, restore the last
known-good snapshot, and never delete the user's data.
"""
from __future__ import annotations

import glob
import os
import subprocess
import sys

import pytest

import graph.store as store_module
from graph import AgentGraphStore

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def _probe(path: str):
    env = dict(os.environ)
    env["PYTHONPATH"] = REPO + os.pathsep + env.get("PYTHONPATH", "")
    return subprocess.run(
        [sys.executable, "-m", "graph.probe", path],
        capture_output=True, text=True, cwd=REPO, env=env, timeout=120,
    )


def test_fresh_database_is_not_integrity_managed(tmp_path):
    """A brand-new database has nothing to verify, so no probe and no snapshot."""
    db = str(tmp_path / "graph.db")
    s = AgentGraphStore(db)
    assert s._managed is False
    s.close()
    assert not glob.glob(db + ".unsound-*")
    # close() must not snapshot an unmanaged database
    assert not os.path.exists(db + store_module.GOOD_SUFFIX)


def test_existing_database_is_integrity_managed(tmp_path, monkeypatch):
    monkeypatch.setattr(store_module, "_MANAGED_MIN_BYTES", 0)
    db = str(tmp_path / "graph.db")
    s = AgentGraphStore(db)
    assert s._managed is False  # file does not exist yet, so not managed on first open
    s.close()
    s2 = AgentGraphStore(db)
    assert s2._managed is True  # now the file exists and the threshold is 0
    s2.close()


def test_probe_passes_on_a_sound_database(tmp_path):
    db = str(tmp_path / "graph.db")
    AgentGraphStore(db).close()
    r = _probe(db)
    assert r.returncode == 0, r.stderr
    assert "probe ok" in r.stdout


def test_probe_fails_on_a_non_database_file(tmp_path):
    junk = tmp_path / "not_a_db"
    junk.write_bytes(b"this is not a kuzu database" * 100)
    r = _probe(str(junk))
    assert r.returncode == 1


def test_close_writes_a_verified_snapshot(tmp_path, monkeypatch):
    monkeypatch.setattr(store_module, "_MANAGED_MIN_BYTES", 0)
    db = str(tmp_path / "graph.db")
    s = AgentGraphStore(db)
    s.close()
    good = db + store_module.GOOD_SUFFIX
    s2 = AgentGraphStore(db)  # managed
    s2.set_user_memory("integrity_key", "integrity_value")
    s2.close()
    assert os.path.exists(good), "close() should leave a known-good snapshot"
    assert _probe(good).returncode == 0, "the snapshot must itself be sound"


def test_unsound_database_is_quarantined_and_restored_from_snapshot(tmp_path, monkeypatch):
    monkeypatch.setattr(store_module, "_MANAGED_MIN_BYTES", 0)
    db = str(tmp_path / "graph.db")

    # Build a database with data, then close it so a verified snapshot exists.
    AgentGraphStore(db).close()  # first open creates the file (unmanaged)
    first = AgentGraphStore(db)  # now managed: close() writes the snapshot
    first.set_user_memory("survivor", "kept across recovery")
    first.close()
    good = db + store_module.GOOD_SUFFIX
    assert os.path.exists(good)

    # Simulate a database that opens but is unsound: the next open must not trust it.
    real_preflight = store_module.AgentGraphStore._preflight
    calls = {"n": 0}

    def fake_preflight(self, path, repair=False):
        calls["n"] += 1
        return "unsound" if calls["n"] == 1 else real_preflight(self, path, repair=repair)

    monkeypatch.setattr(store_module.AgentGraphStore, "_preflight", fake_preflight)

    healed = AgentGraphStore(db)
    try:
        quarantined = glob.glob(db + ".unsound-*")
        assert quarantined, "the unsound file must be quarantined, not deleted"
        # data survived: it was restored from the snapshot
        memories = healed.get_all_user_memory()
        assert any(m.get("key") == "survivor" for m in memories), memories
    finally:
        healed.close()


def test_probe_reports_busy_when_another_writer_holds_the_lock(tmp_path):
    """Lock contention is exit 3, not 'unsound' -- it must never trigger a repair."""
    db = str(tmp_path / "graph.db")
    holder = AgentGraphStore(db)  # holds the Kuzu file lock
    try:
        r = _probe(db)
        assert r.returncode == 3, (r.returncode, r.stderr)
        assert "busy" in r.stderr.lower()
    finally:
        holder.close()


def test_managed_open_refuses_a_second_writer_instead_of_quarantining(tmp_path, monkeypatch):
    """A second store on a live database must raise, not quarantine the healthy file."""
    monkeypatch.setattr(store_module, "_MANAGED_MIN_BYTES", 0)
    db = str(tmp_path / "graph.db")
    holder = AgentGraphStore(db)
    try:
        with pytest.raises(RuntimeError):
            AgentGraphStore(db)
        assert not glob.glob(db + ".unsound-*"), "contention must not quarantine the database"
    finally:
        holder.close()


def test_fresh_start_when_there_is_no_usable_snapshot(tmp_path, monkeypatch):
    monkeypatch.setattr(store_module, "_MANAGED_MIN_BYTES", 0)
    db = str(tmp_path / "graph.db")
    AgentGraphStore(db).close()
    good = db + store_module.GOOD_SUFFIX
    if os.path.exists(good):
        os.remove(good)

    monkeypatch.setattr(
        store_module.AgentGraphStore, "_preflight",
        lambda self, path, repair=False: "unsound",
    )
    s = AgentGraphStore(db)  # must not raise; starts fresh
    try:
        assert glob.glob(db + ".unsound-*")
        # the store is usable after starting fresh
        s.set_user_memory("fresh", "ok")
        assert s.get_all_user_memory()
    finally:
        s.close()
