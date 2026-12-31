"""The Workspace and Jobs draw each cut to scale on its recording, so both need the recording's length."""
from __future__ import annotations

import json
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from engine import app as app_module
from engine.database import Database
from engine.models import Job, Project


def _save(db: Database, job_id: str, private: dict) -> None:
    db.save_project(Project(
        id=f"p-{job_id}", name="Talk", mode="clip", style="educational", state="complete",
        source_name="talk.mp4", source_kind="upload", requested_count=1,
    ))
    db.save_job(Job(
        id=job_id, project_id=f"p-{job_id}", mode="clip", state="complete", stage="complete",
        stage_label="1 clip ready", progress=100, style="educational",
    ), private)


@pytest.fixture
def db(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Database:
    database = Database(tmp_path / "s6-cut.sqlite3")
    monkeypatch.setattr(app_module, "db", database)
    return database


def test_job_list_and_single_job_report_the_same_source_length(db: Database) -> None:
    _save(db, "probed", {"source_metadata": {"duration": 102.8, "width": 1920}})
    _save(db, "downloading", {"url": "https://www.youtube.com/watch?v=abc"})
    client = TestClient(app_module.app)

    listed = {job["id"]: job.get("sourceDurationSeconds") for job in client.get("/api/v1/jobs").json()}

    assert listed == {"probed": 102.8, "downloading": None}
    assert client.get("/api/v1/jobs/probed").json()["sourceDurationSeconds"] == 102.8
    assert "sourceDurationSeconds" not in client.get("/api/v1/jobs/downloading").json()


def test_a_saved_job_never_carries_the_computed_length(db: Database) -> None:
    """Models forbid unknown fields, so a stored one would stop an older engine from starting on this database."""
    _save(db, "probed", {"source_metadata": {"duration": 60}})

    with db._connect() as connection:
        saved = json.loads(connection.execute("SELECT payload FROM jobs").fetchone()["payload"])

    assert "sourceDurationSeconds" not in saved


def test_a_source_length_is_read_from_the_database_once(db: Database, monkeypatch: pytest.MonkeyPatch) -> None:
    _save(db, "probed", {"source_metadata": {"duration": 60}, "transcript": {"words": [{"word": "hi"}] * 50}})
    _save(db, "waiting", {})
    connect, opened = db._connect, []
    monkeypatch.setattr(db, "_connect", lambda: opened.append(1) or connect())

    assert db.source_durations(["probed"]) == {"probed": 60.0}
    assert db.source_durations(["probed"]) == {"probed": 60.0}
    assert len(opened) == 1

    # A source that has no length yet is looked up again, so it appears once it is probed.
    assert db.source_durations(["probed", "waiting"]) == {"probed": 60.0}
    _save(db, "waiting", {"source_metadata": {"duration": 12.5}})
    assert db.source_durations(["probed", "waiting"]) == {"probed": 60.0, "waiting": 12.5}


@pytest.mark.parametrize("metadata", [None, "broken", {}, {"duration": None}, {"duration": "sixty"}, {"duration": 0}, {"duration": -4}])
def test_an_unusable_source_length_is_left_out(db: Database, metadata: object) -> None:
    _save(db, "odd", {"source_metadata": metadata})

    assert db.source_durations(["odd"]) == {}
