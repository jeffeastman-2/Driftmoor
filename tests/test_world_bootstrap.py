"""Concurrent first opens must never observe an incomplete campaign."""
from concurrent.futures import ProcessPoolExecutor
import multiprocessing

import pytest

from engine import world_db


def _sync_workers(gate):
    gate.wait(timeout=30)


def _open_world(path):
    database = world_db.WorldDatabase(path)
    created = database.bootstrap_if_needed()
    with database.connect() as db:
        stamp = db.execute(
            "SELECT value FROM world_meta WHERE key='bootstrapped_at'"
        ).fetchone()[0]
        scenes = db.execute("SELECT count(*) FROM authored_documents").fetchone()[0]
    return created, stamp, scenes


def test_concurrent_first_open(tmp_path):
    path = tmp_path / "new" / "world.sqlite3"
    ctx = multiprocessing.get_context("spawn")
    workers = 6
    with ProcessPoolExecutor(
        workers, mp_context=ctx, initializer=_sync_workers,
        initargs=(ctx.Barrier(workers),),
    ) as pool:
        results = list(pool.map(_open_world, [path] * workers))
    assert sum(created for created, _, _ in results) == 1
    assert len({(stamp, count) for _, stamp, count in results}) == 1
    assert results[0][2] > 0
    with world_db.WorldDatabase(path).connect() as db:
        assert db.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
        assert not db.execute("PRAGMA foreign_key_check").fetchall()


def test_failed_import_is_retried(tmp_path, monkeypatch):
    path = tmp_path / "world.sqlite3"
    monkeypatch.setenv("DRIFTMOOR_WORLD_DB", str(path))
    monkeypatch.setattr(world_db, "_active_database", None)
    with monkeypatch.context() as patch:
        patch.setattr(world_db.WorldDatabase, "_authored_paths", lambda self: [])
        with pytest.raises(RuntimeError, match="No authored Markdown"):
            world_db.ensure_world_database()
    assert world_db._active_database is None
    with world_db.ensure_world_database().connect() as db:
        assert db.execute("SELECT 1 FROM world_meta WHERE key='bootstrapped_at'").fetchone()


def test_unknown_schema_stays_untouched(tmp_path):
    database = world_db.WorldDatabase(tmp_path / "other.sqlite3")
    with database.connect() as db:
        db.execute("CREATE TABLE unrelated (note TEXT)")
    with pytest.raises(RuntimeError, match="missing its schema"):
        database.bootstrap_if_needed()
    with database.connect() as db:
        assert [r[0] for r in db.execute("SELECT name FROM sqlite_master")] == ["unrelated"]
