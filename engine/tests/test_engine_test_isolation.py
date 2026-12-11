"""The suite's shared engine must not carry queued work or a loop-bound queue
between TestClient sessions (see conftest.reset_shared_engine)."""
from __future__ import annotations

import time

import pytest
from fastapi.testclient import TestClient

from conftest import reset_shared_engine
from engine.app import app, db, manager
from engine.models import Job, Project


def _run_one_job(job_id: str, processed: list[str]) -> None:
    with TestClient(app) as client:
        client.portal.call(manager.enqueue, job_id)
        deadline = time.monotonic() + 5
        while job_id not in processed and time.monotonic() < deadline:
            time.sleep(.01)
        assert job_id in processed, "the engine worker never picked the job up"
        assert all(not worker.done() for worker in manager.workers), "an engine worker died"


def test_worker_drains_queue_in_a_later_engine_session(monkeypatch: pytest.MonkeyPatch) -> None:
    processed: list[str] = []
    monkeypatch.setattr(manager, "_process", processed.append)

    _run_one_job("isolation-first", processed)
    reset_shared_engine()
    _run_one_job("isolation-second", processed)


def test_reset_closes_out_leftover_live_jobs() -> None:
    project = Project(
        id="p-isolation-leftover", name="leftover", mode="clip", style="educational",
        state="queued", source_name="clip.mp4", source_kind="upload", requested_count=1,
    )
    db.save_project(project)
    job = Job(
        id="j-isolation-leftover", project_id=project.id, mode="clip", processing_mode="fast",
        state="recovered", stage="queued", stage_label="Recovered after engine restart", progress=0, style="educational",
    )
    db.save_job(job, {"count": 1})

    reset_shared_engine()

    saved = db.get_job(job.id)
    assert saved is not None and saved.state == "failed"
    assert db.get_job_private(job.id) == {"count": 1}
    assert job.id not in {live.id for live in db.list_jobs(states=("queued", "active", "recovered", "paused", "stalled"))}
