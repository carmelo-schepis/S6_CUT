from __future__ import annotations

import asyncio
import uuid
from dataclasses import replace
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from engine import app as app_module
from engine.database import Database
from engine.jobs import JobManager, MediaError
from engine.library import LibraryRules
from engine.models import Clip, Job, Project
from engine.providers import ProfileService
from engine.security import SecretVault


def _cluster(tmp_path: Path) -> tuple[Database, JobManager]:
    settings = replace(app_module.settings, data_path=tmp_path)
    database = Database(tmp_path / "db.sqlite3")
    rules = LibraryRules(database, tmp_path / "library")
    manager = JobManager(
        database, rules, ProfileService(database, SecretVault(tmp_path / "secrets" / "instance.key")), settings,
    )
    return database, manager


def _persist(
    database: Database,
    *,
    job_state: str,
    clip_state: str = "complete",
    clips: list[Clip] | None = None,
) -> Job:
    suffix = uuid.uuid4().hex[:8]
    clip = Clip(
        id=f"clip-{suffix}", index=1, state=clip_state, start=0, end=10, duration=10,
        opening_line="fixture", output_name="01-cut.mp4" if clip_state == "complete" else None,
    )
    job = Job(
        id=f"job-{suffix}", project_id=f"proj-{suffix}", mode="clip", state=job_state,
        stage=job_state, stage_label="Fixture", progress=100 if job_state == "complete" else 0,
        style="educational", clips=clips if clips is not None else [clip],
    )
    database.save_project(Project(
        id=job.project_id, name="Retry guard", mode="clip", style="educational", state=job_state,
        source_name="source.mp4", source_kind="upload", requested_count=1, latest_job_id=job.id,
    ))
    database.save_job(job, {})
    return job


def test_retry_failed_rejects_jobs_without_failed_clips(tmp_path: Path) -> None:
    database, manager = _cluster(tmp_path)
    job = _persist(database, job_state="complete", clip_state="complete")
    enqueue_calls: list[str] = []

    async def observe_enqueue(job_id: str) -> None:
        enqueue_calls.append(job_id)

    original = manager.enqueue
    manager.enqueue = observe_enqueue  # type: ignore[method-assign]

    with pytest.raises(MediaError, match="no failed clips"):
        asyncio.run(manager.control(job.id, "retry-failed"))

    assert enqueue_calls == []
    saved = database.get_job(job.id)
    assert saved is not None
    assert saved.state == "complete"


def test_retry_failed_api_returns_conflict_when_nothing_failed(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    database, manager = _cluster(tmp_path)
    monkeypatch.setattr(app_module, "db", database)
    monkeypatch.setattr(app_module, "manager", manager)
    job = _persist(database, job_state="failed", clips=[])
    client = TestClient(app_module.app)

    response = client.post(f"/api/v1/jobs/{job.id}/control/retry-failed")
    assert response.status_code == 409
    assert "no failed clips" in response.json()["detail"].lower()
    assert database.get_job(job.id).state == "failed"