"""Regression tests for clip retry and retry-failed state guards and queue-full rollback."""
from __future__ import annotations

import asyncio
from dataclasses import replace
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from engine import app as app_module
from engine.config import Settings
from engine.database import Database
from engine.jobs import JobManager, QueueFullError
from engine.library import LibraryRules
from engine.media import MediaError
from engine.models import Clip, Job, Project, now_iso
from engine.providers import ProfileService
from engine.security import SecretVault


def _cluster(tmp_path: Path) -> tuple[Database, JobManager]:
    test_settings: Settings = replace(app_module.settings, data_path=tmp_path)
    db = Database(tmp_path / "s6-cut.sqlite3")
    profiles = ProfileService(db, SecretVault(tmp_path / "secrets" / "instance.key"))
    return db, JobManager(db, LibraryRules(db, tmp_path / "library"), profiles, test_settings)


def _seed_job(db: Database, manager: JobManager, *, job_id: str, project_id: str, state: str, clips: list[Clip]) -> Job:
    stamp = now_iso()
    steps = manager._fast_steps()
    for step in steps[:3]:
        step.status = "complete"
        step.started_at = step.completed_at = stamp
    if state == "active":
        steps[3].status = "active"
        steps[3].started_at = stamp
        steps[3].detail = "Rendering fast cut 2 of 2"
    elif state in {"partial", "failed", "cancelled_kept"}:
        steps[3].status = "failed" if state == "failed" else "skipped"
        steps[3].started_at = steps[3].completed_at = stamp
    elif state == "complete":
        for step in steps[3:]:
            step.status = "complete"
            step.started_at = step.completed_at = stamp
    project = Project(
        id=project_id, name="Retry Test", mode="clip", style="educational", state=state,
        source_name="source.mp4", source_kind="upload", requested_count=len(clips), latest_job_id=job_id,
    )
    job = Job(
        id=job_id, project_id=project_id, mode="clip", processing_mode="fast",
        state=state, stage="render" if state == "active" else state, stage_label=f"State {state}",
        progress=50 if state == "active" else 100, style="educational",
        clips=clips, steps=steps, error="Clip failed" if state in {"partial", "failed"} else None,
    )
    db.save_project(project)
    db.save_job(job, {"source_kind": "upload"})
    return job


@pytest.mark.parametrize("state", ["active", "queued", "paused", "cancelled_kept"])
def test_retry_clip_rejects_non_retryable_job_state_without_mutating_or_enqueuing(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, state: str
) -> None:
    db, manager = _cluster(tmp_path)
    monkeypatch.setattr(app_module, "db", db)
    monkeypatch.setattr(app_module, "manager", manager)
    clips = [
        Clip(id="clip-failed", index=1, state="failed", start=0.0, end=10.0, duration=10.0, opening_line="c1", error="ffmpeg failed"),
        Clip(id="clip-other", index=2, state="rendering" if state == "active" else "complete", start=10.0, end=20.0, duration=10.0, opening_line="c2"),
    ]
    _seed_job(db, manager, job_id=f"job-{state}", project_id=f"proj-{state}", state=state, clips=clips)

    client = TestClient(app_module.app)
    response = client.post(f"/api/v1/jobs/job-{state}/clips/clip-failed/retry")
    assert response.status_code == 409, response.text

    stored_job = db.get_job(f"job-{state}")
    stored_project = db.get_project(f"proj-{state}")
    assert stored_job is not None and stored_job.state == state
    assert stored_job.clips[0].state == "failed"
    assert stored_job.clips[0].error == "ffmpeg failed"
    assert stored_project is not None and stored_project.state == state
    assert manager.queue.qsize() == 0


def test_retry_clip_rolls_back_state_and_returns_429_on_queue_full_race(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    db, manager = _cluster(tmp_path)
    monkeypatch.setattr(app_module, "db", db)
    monkeypatch.setattr(app_module, "manager", manager)
    clips = [
        Clip(id="clip-failed", index=1, state="failed", start=0.0, end=10.0, duration=10.0, opening_line="c1", error="encode error"),
        Clip(id="clip-ok", index=2, state="complete", start=10.0, end=20.0, duration=10.0, opening_line="c2", output_name="02-cut.mp4", library_asset_id="asset-2", blob_id="blob-2"),
    ]
    _seed_job(db, manager, job_id="job-race", project_id="proj-race", state="partial", clips=clips)

    async def fail_enqueue(_job_id: str, *, tolerate_full: bool = False) -> None:
        raise QueueFullError("The local render queue is full.")

    monkeypatch.setattr(manager, "enqueue", fail_enqueue)

    client = TestClient(app_module.app)
    response = client.post("/api/v1/jobs/job-race/clips/clip-failed/retry")
    assert response.status_code == 429, response.text

    stored_job = db.get_job("job-race")
    stored_project = db.get_project("proj-race")
    assert stored_job is not None and stored_job.state == "partial"
    assert stored_job.clips[0].state == "failed"
    assert stored_job.clips[0].error == "encode error"
    assert stored_project is not None and stored_project.state == "partial"


@pytest.mark.parametrize("state", ["active", "queued", "paused", "cancelled_kept", "complete"])
def test_control_retry_failed_rejects_non_retryable_job_states(tmp_path: Path, state: str) -> None:
    db, manager = _cluster(tmp_path)
    clips = [
        Clip(
            id="clip-1", index=1,
            state="complete" if state == "complete" else "failed",
            start=0.0, end=10.0, duration=10.0, opening_line="c1",
            error=None if state == "complete" else "ffmpeg failed",
        ),
    ]
    _seed_job(db, manager, job_id=f"ctl-{state}", project_id=f"ctl-proj-{state}", state=state, clips=clips)

    with pytest.raises(MediaError):
        asyncio.run(manager.control(f"ctl-{state}", "retry-failed"))

    stored_job = db.get_job(f"ctl-{state}")
    assert stored_job is not None and stored_job.state == state
    assert stored_job.clips[0].state == ("complete" if state == "complete" else "failed")
    assert manager.queue.qsize() == 0


def test_retry_clip_succeeds_for_partial_job_with_failed_clip(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    db, manager = _cluster(tmp_path)
    monkeypatch.setattr(app_module, "db", db)
    monkeypatch.setattr(app_module, "manager", manager)
    clips = [
        Clip(id="clip-failed", index=1, state="failed", start=0.0, end=10.0, duration=10.0, opening_line="c1", error="encode error"),
        Clip(id="clip-ok", index=2, state="complete", start=10.0, end=20.0, duration=10.0, opening_line="c2", output_name="02-cut.mp4", library_asset_id="asset-2", blob_id="blob-2"),
    ]
    _seed_job(db, manager, job_id="job-ok", project_id="proj-ok", state="partial", clips=clips)

    client = TestClient(app_module.app)
    response = client.post("/api/v1/jobs/job-ok/clips/clip-failed/retry")
    assert response.status_code == 200, response.text
    stored_job = db.get_job("job-ok")
    assert stored_job is not None and stored_job.state == "queued"
    assert stored_job.clips[0].state == "queued"
    assert stored_job.clips[0].error is None
    assert stored_job.clips[1].state == "complete"
    assert manager.queue.qsize() == 1
