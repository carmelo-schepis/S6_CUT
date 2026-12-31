import json
import sqlite3
from pathlib import Path

import pytest

from engine.database import Database


def test_context_managed_database_connection_closes_after_commit(tmp_path: Path):
    database = Database(tmp_path / "s6-cut.sqlite3")
    connection = database._connect()

    with connection as managed:
        managed.execute(
            "INSERT INTO analysis_cache(cache_key,created_at,payload) VALUES(?,?,?)",
            ("connection-close", "2026-06-05T00:00:00+00:00", '{"saved":true}'),
        )

    assert database.cache_get("connection-close") == {"saved": True}
    with pytest.raises(sqlite3.ProgrammingError, match="closed"):
        connection.execute("SELECT 1")


def test_context_managed_database_connection_closes_after_rollback(tmp_path: Path):
    database = Database(tmp_path / "s6-cut.sqlite3")
    connection = database._connect()

    with pytest.raises(RuntimeError, match="rollback probe"):
        with connection as managed:
            managed.execute(
                "INSERT INTO analysis_cache(cache_key,created_at,payload) VALUES(?,?,?)",
                ("rollback-close", "2026-06-05T00:00:00+00:00", '{"saved":true}'),
            )
            raise RuntimeError("rollback probe")

    assert database.cache_get("rollback-close") is None
    with pytest.raises(sqlite3.ProgrammingError, match="closed"):
        connection.execute("SELECT 1")


def test_analysis_cache_get_treats_corrupt_payload_as_miss(tmp_path: Path):
    database = Database(tmp_path / "s6-cut.sqlite3")
    database.cache_put("transcript-cache", "2026-06-05T00:00:00+00:00", {"words": []})

    with database._connect() as connection:
        connection.execute(
            "UPDATE analysis_cache SET payload=? WHERE cache_key=?",
            ("not-json", "transcript-cache"),
        )

    assert database.cache_get("transcript-cache") is None

    with database._connect() as connection:
        row = connection.execute(
            "SELECT payload FROM analysis_cache WHERE cache_key=?",
            ("transcript-cache",),
        ).fetchone()
    assert row is None


def test_analysis_cache_cleanup_keeps_a_row_replaced_by_another_worker(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    database = Database(tmp_path / "s6-cut.sqlite3")
    database.cache_put("transcript-cache", "2026-06-05T00:00:00+00:00", {"words": []})
    with database._connect() as connection:
        connection.execute("UPDATE analysis_cache SET payload='not-json'")
    real_loads = json.loads

    def replace_then_parse(text, *args, **kwargs):
        monkeypatch.setattr("engine.database.json.loads", real_loads)
        database.cache_put("transcript-cache", "2026-06-05T00:00:01+00:00", {"words": ["fresh"]})
        return real_loads(text, *args, **kwargs)

    monkeypatch.setattr("engine.database.json.loads", replace_then_parse)
    assert database.cache_get("transcript-cache") is None
    assert database.cache_get("transcript-cache") == {"words": ["fresh"]}


def test_held_connection_keeps_the_wal_between_saves_and_folds_it_in_on_close(tmp_path: Path):
    database = Database(tmp_path / "s6-cut.sqlite3")
    wal = tmp_path / "s6-cut.sqlite3-wal"

    database.cache_put("alone", "2026-06-05T00:00:00+00:00", {"saved": True})
    assert not wal.exists(), "with no other connection SQLite checkpoints and deletes the WAL on every close"

    held = database.keep_open()
    database.cache_put("held", "2026-06-05T00:00:00+00:00", {"saved": True})
    assert wal.stat().st_size > 0
    assert database.cache_get("held") == {"saved": True}
    held.close()

    assert not wal.exists()
    # The database file alone now holds every save, so a stopped engine backs up cleanly.
    with sqlite3.connect(f"file:{tmp_path / 's6-cut.sqlite3'}?mode=ro", uri=True) as copy:
        assert copy.execute("SELECT COUNT(*) FROM analysis_cache").fetchone()[0] == 2


def test_engine_holds_a_connection_only_while_it_runs():
    from fastapi.testclient import TestClient

    from engine.app import app, db

    wal = Path(f"{db.path}-wal")
    with TestClient(app):
        db.cache_put("engine-running", "2026-06-05T00:00:00+00:00", {"saved": True})
        assert wal.stat().st_size > 0
    assert not wal.exists()
