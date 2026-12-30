from __future__ import annotations

import asyncio
import json
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from engine import app as app_module
from engine import jobs as jobs_module
from engine import media as media_module
from engine.jobs import QueueFullError
from engine.media import MediaError
from engine.models import Clip, Job, ProcessingStep, now_iso
from engine.tests.test_steps import _clip_job, _cluster, _fake_plan, _fake_probe, _fake_render, _project


def test_retry_failed_does_not_clobber_completed_checkpoint_when_worker_finishes_during_enqueue(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """retry-failed must persist before enqueue and not overwrite a worker's terminal checkpoint afterwards."""

    test_db, test_manager = _cluster(tmp_path)
    monkeypatch.setattr("engine.jobs.probe", _fake_probe)
    monkeypatch.setattr(media_module, "plan_fast_windows", _fake_plan)

    def err_second(source: Path, output: Path, *, start: float, end: float, aspect: str, has_audio: bool, settings) -> None:
        output.parent.mkdir(parents=True, exist_ok=True)
        if abs(end - 22.0) < 0.01:
            raise MediaError("retry-me")
        output.write_bytes(b"ok")

    monkeypatch.setattr(media_module, "render_fast_clip", err_second)

    source = tmp_path / "retry-race.mp4"
    source.write_bytes(b"fake")
    _clip_job(test_db, "retry-race", "retry-race-proj", mode="fast", source=source, count=3)
    test_manager._process("retry-race")
    assert test_db.get_job("retry-race").state == "partial"

    monkeypatch.setattr(media_module, "render_fast_clip", _fake_render)
    worker_committed_complete = False

    async def enqueue_runs_worker_immediately(job_id: str, *, tolerate_full: bool = False) -> None:
        nonlocal worker_committed_complete
        # Worker must already see queued state before it starts.
        assert test_db.get_job(job_id).state == "queued"
        test_manager._process(job_id)
        mid = test_db.get_job(job_id)
        assert mid is not None and mid.state == "complete"
        worker_committed_complete = True

    monkeypatch.setattr(test_manager, "enqueue", enqueue_runs_worker_immediately)

    result = asyncio.run(test_manager.control("retry-race", "retry-failed"))
    assert worker_committed_complete
    final = test_db.get_job("retry-race")
    assert final is not None
    assert result.state == "complete"
    assert final.state == "complete", (result.state, final.state, [c.state for c in final.clips])
    assert all(clip.state == "complete" for clip in final.clips)


def test_retry_failed_rejects_while_worker_still_holds_job_lock(tmp_path: Path) -> None:
    """A retry arriving while the previous worker still holds the job lock must be rejected, not dropped."""

    test_db, test_manager = _cluster(tmp_path)
    t = now_iso()
    _project(test_db, "lock-proj")
    job = Job(
        id="lock-job",
        project_id="lock-proj",
        mode="clip",
        style="funny",
        progress=100,
        state="partial",
        stage="complete",
        stage_label="1 clip ready",
        created_at=t,
        updated_at=t,
        clips=[
            Clip(id="c1", index=1, state="complete", start=0, end=10, duration=10, opening_line="c1", output_name="01.mp4"),
            Clip(id="c2", index=2, state="failed", start=10, end=20, duration=10, opening_line="c2", error="boom"),
        ],
        steps=[
            ProcessingStep(id="render", label="Render", status="complete", started_at=t, completed_at=t),
            ProcessingStep(id="verify", label="Verify", status="complete", started_at=t, completed_at=t),
            ProcessingStep(id="ready", label="Ready", status="pending"),
        ],
    )
    test_db.save_job(job, {})

    lock = test_manager.job_locks["lock-job"]
    assert lock.acquire(blocking=False)
    try:
        with pytest.raises(MediaError, match="still finishing"):
            asyncio.run(test_manager.control("lock-job", "retry-failed"))
        with pytest.raises(MediaError, match="still finishing"):
            asyncio.run(test_manager.retry_clip("lock-job", "c2"))
    finally:
        lock.release()

    unchanged = test_db.get_job("lock-job")
    assert unchanged is not None
    assert unchanged.state == "partial"
    assert unchanged.clips[1].state == "failed"


def test_finish_render_steps_persists_terminal_state_and_ready_step_atomically(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """_finish_render_steps must not save a terminal state before the ready step is terminal."""

    test_db, test_manager = _cluster(tmp_path)
    monkeypatch.setattr("engine.jobs.probe", _fake_probe)
    monkeypatch.setattr(media_module, "plan_fast_windows", _fake_plan)

    def err_second(source: Path, output: Path, *, start: float, end: float, aspect: str, has_audio: bool, settings) -> None:
        output.parent.mkdir(parents=True, exist_ok=True)
        if abs(end - 22.0) < 0.01:
            raise MediaError("retry-me")
        output.write_bytes(b"ok")

    monkeypatch.setattr(media_module, "render_fast_clip", err_second)

    observed_partial_ready_statuses: list[str] = []
    original_save = test_manager._save

    def spy_save(job: Job, private=None, *, _check_deleting: bool = True) -> None:
        if job.state in {"complete", "partial", "failed"}:
            ready = next((s for s in job.steps if s.id == "ready"), None)
            if ready is not None:
                observed_partial_ready_statuses.append(ready.status)
        original_save(job, private, _check_deleting=_check_deleting)

    monkeypatch.setattr(test_manager, "_save", spy_save)

    source = tmp_path / "atomic-finish.mp4"
    source.write_bytes(b"fake")
    _clip_job(test_db, "atomic-finish", "atomic-finish-proj", mode="fast", source=source, count=3)
    test_manager._process("atomic-finish")

    assert observed_partial_ready_statuses == ["complete"]


def test_retry_failed_recovers_partial_job_from_outer_exception_without_failed_clips(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """A partial job interrupted by a transient finalization/outer failure must still recover via retry-failed."""

    test_db, test_manager = _cluster(tmp_path)
    monkeypatch.setattr("engine.jobs.probe", _fake_probe)
    monkeypatch.setattr(media_module, "plan_fast_windows", _fake_plan)
    monkeypatch.setattr(media_module, "render_fast_clip", _fake_render)

    source = tmp_path / "partial-outer.mp4"
    source.write_bytes(b"fake")
    _clip_job(test_db, "partial-outer", "partial-outer-proj", mode="fast", source=source, count=2)

    original_finish = test_manager._finish_render_steps
    failed_once = False

    def fail_finish_once(*args, **kwargs):
        nonlocal failed_once
        if not failed_once:
            failed_once = True
            raise RuntimeError("transient finalization failure")
        return original_finish(*args, **kwargs)

    monkeypatch.setattr(test_manager, "_finish_render_steps", fail_finish_once)
    test_manager._process("partial-outer")

    after_crash = test_db.get_job("partial-outer")
    assert after_crash is not None
    assert after_crash.state == "partial"
    assert after_crash.stage == "failed"
    assert all(clip.state == "complete" for clip in after_crash.clips)

    async def no_enqueue(_job_id: str, *, tolerate_full: bool = False) -> None:
        return None

    monkeypatch.setattr(test_manager, "enqueue", no_enqueue)
    requeued = asyncio.run(test_manager.control("partial-outer", "retry-failed"))
    assert requeued.state == "queued"

    test_manager._process("partial-outer")
    recovered = test_db.get_job("partial-outer")
    assert recovered is not None
    assert recovered.state == "complete"


def test_retry_failed_rejects_clean_partial_and_unknown_action(tmp_path: Path) -> None:
    """retry-failed still rejects a partial job with nothing left to retry, and unknown actions raise MediaError."""

    test_db, test_manager = _cluster(tmp_path)
    t = now_iso()
    _project(test_db, "clean-partial-proj")
    job = Job(
        id="clean-partial",
        project_id="clean-partial-proj",
        mode="clip",
        style="funny",
        progress=100,
        state="partial",
        stage="complete",
        stage_label="2 clips ready",
        created_at=t,
        updated_at=t,
        clips=[
            Clip(id="c1", index=1, state="complete", start=0, end=10, duration=10, opening_line="c1", output_name="01.mp4"),
            Clip(id="c2", index=2, state="complete", start=10, end=20, duration=10, opening_line="c2", output_name="02.mp4"),
        ],
        steps=[
            ProcessingStep(id="render", label="Render", status="complete", started_at=t, completed_at=t),
            ProcessingStep(id="verify", label="Verify", status="complete", started_at=t, completed_at=t),
            ProcessingStep(id="ready", label="Ready", status="complete", started_at=t, completed_at=t),
        ],
    )
    test_db.save_job(job, {})

    with pytest.raises(MediaError, match="no failed outputs"):
        asyncio.run(test_manager.control("clean-partial", "retry-failed"))
    with pytest.raises(MediaError, match="Unknown job control action"):
        asyncio.run(test_manager.control("clean-partial", "not-a-real-action"))


def test_retry_failed_state_json_write_failure_does_not_strand_job_as_queued(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """If state.json replace fails during _save, SQLite must keep the prior partial state so retry still works."""

    test_db, test_manager = _cluster(tmp_path)
    t = now_iso()
    _project(test_db, "io-proj")
    job = Job(
        id="io-job",
        project_id="io-proj",
        mode="clip",
        style="funny",
        progress=100,
        state="partial",
        stage="complete",
        stage_label="1 clip ready",
        created_at=t,
        updated_at=t,
        clips=[
            Clip(id="c1", index=1, state="complete", start=0, end=10, duration=10, opening_line="c1", output_name="01.mp4"),
            Clip(id="c2", index=2, state="failed", start=10, end=20, duration=10, opening_line="c2", error="boom"),
        ],
        steps=[
            ProcessingStep(id="render", label="Render", status="complete", started_at=t, completed_at=t),
            ProcessingStep(id="verify", label="Verify", status="complete", started_at=t, completed_at=t),
            ProcessingStep(id="ready", label="Ready", status="complete", started_at=t, completed_at=t),
        ],
    )
    test_db.save_job(job, {})
    proj = test_db.get_project("io-proj")
    assert proj is not None
    proj.state = "partial"
    proj.latest_job_id = "io-job"
    test_db.save_project(proj)

    def fail_replace(_src, _dst):
        raise OSError("disk full")

    monkeypatch.setattr(jobs_module.os, "replace", fail_replace)
    with pytest.raises(OSError, match="disk full"):
        asyncio.run(test_manager.control("io-job", "retry-failed"))

    after = test_db.get_job("io-job")
    after_proj = test_db.get_project("io-proj")
    assert after is not None and after.state == "partial"
    assert after.clips[1].state == "failed"
    assert after_proj is not None and after_proj.state == "partial"


def test_retry_failed_and_retry_clip_rollback_on_queue_full_and_reject_cancelled_kept(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """QueueFullError rolls back job+project state, and cancelled_kept rejects both bulk and single-clip retry."""

    test_db, test_manager = _cluster(tmp_path)
    t = now_iso()
    _project(test_db, "rb-proj")
    job = Job(
        id="rb-job",
        project_id="rb-proj",
        mode="clip",
        style="funny",
        progress=100,
        state="partial",
        stage="complete",
        stage_label="1 clip ready",
        created_at=t,
        updated_at=t,
        clips=[
            Clip(id="c1", index=1, state="complete", start=0, end=10, duration=10, opening_line="c1", output_name="01.mp4"),
            Clip(id="c2", index=2, state="failed", start=10, end=20, duration=10, opening_line="c2", error="boom"),
        ],
        steps=[
            ProcessingStep(id="render", label="Render", status="complete", started_at=t, completed_at=t),
            ProcessingStep(id="verify", label="Verify", status="complete", started_at=t, completed_at=t),
            ProcessingStep(id="ready", label="Ready", status="complete", started_at=t, completed_at=t),
        ],
    )
    test_db.save_job(job, {})
    proj = test_db.get_project("rb-proj")
    assert proj is not None
    proj.state = "partial"
    proj.latest_job_id = "rb-job"
    test_db.save_project(proj)

    async def raise_queue_full(_job_id: str, *, tolerate_full: bool = False) -> None:
        raise QueueFullError("queue full")

    monkeypatch.setattr(test_manager, "enqueue", raise_queue_full)

    with pytest.raises(QueueFullError):
        asyncio.run(test_manager.control("rb-job", "retry-failed"))
    assert test_db.get_job("rb-job").state == "partial"
    assert test_db.get_job("rb-job").clips[1].state == "failed"
    assert test_db.get_project("rb-proj").state == "partial"

    with pytest.raises(QueueFullError):
        asyncio.run(test_manager.retry_clip("rb-job", "c2"))
    assert test_db.get_job("rb-job").state == "partial"
    assert test_db.get_job("rb-job").clips[1].state == "failed"
    assert test_db.get_project("rb-proj").state == "partial"

    # Cancelled_kept jobs with failed clips must reject both bulk and single-clip retry cleanly.
    stopped = test_db.get_job("rb-job")
    assert stopped is not None
    stopped.state = "cancelled_kept"
    test_db.save_job(stopped, {})

    with pytest.raises(MediaError, match="finished job"):
        asyncio.run(test_manager.control("rb-job", "retry-failed"))
    with pytest.raises(MediaError, match="finished job"):
        asyncio.run(test_manager.retry_clip("rb-job", "c2"))
    assert test_db.get_job("rb-job").clips[1].state == "failed"


def test_retry_rollback_survives_state_json_and_project_write_failures(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """QueueFullError rollback with failing state.json and save_project errors during _save must not strand SQLite as queued."""

    test_db, test_manager = _cluster(tmp_path)
    t = now_iso()
    _project(test_db, "rb2-proj")
    job = Job(
        id="rb2-job",
        project_id="rb2-proj",
        mode="clip",
        style="funny",
        progress=100,
        state="partial",
        stage="complete",
        stage_label="1 clip ready",
        created_at=t,
        updated_at=t,
        clips=[
            Clip(id="c1", index=1, state="complete", start=0, end=10, duration=10, opening_line="c1", output_name="01.mp4"),
            Clip(id="c2", index=2, state="failed", start=10, end=20, duration=10, opening_line="c2", error="boom"),
        ],
        steps=[
            ProcessingStep(id="render", label="Render", status="complete", started_at=t, completed_at=t),
            ProcessingStep(id="verify", label="Verify", status="complete", started_at=t, completed_at=t),
            ProcessingStep(id="ready", label="Ready", status="complete", started_at=t, completed_at=t),
        ],
    )
    test_db.save_job(job, {})
    proj = test_db.get_project("rb2-proj")
    assert proj is not None
    proj.state = "partial"
    proj.latest_job_id = "rb2-job"
    test_db.save_project(proj)

    # Case 1: enqueue raises QueueFullError AND os.replace fails during rollback
    real_replace = jobs_module.os.replace
    fail_replace_flag = False

    def maybe_fail_replace(src, dst):
        if fail_replace_flag:
            raise OSError("disk full during rollback")
        return real_replace(src, dst)

    async def fail_enqueue_with_disk_error(_job_id: str, *, tolerate_full: bool = False) -> None:
        nonlocal fail_replace_flag
        fail_replace_flag = True
        raise QueueFullError("queue full")

    monkeypatch.setattr(jobs_module.os, "replace", maybe_fail_replace)
    monkeypatch.setattr(test_manager, "enqueue", fail_enqueue_with_disk_error)

    with pytest.raises(QueueFullError):
        asyncio.run(test_manager.control("rb2-job", "retry-failed"))
    assert test_db.get_job("rb2-job").state == "partial"
    assert test_db.get_project("rb2-proj").state == "partial"

    # Case 2: save_project fails during _save before enqueue
    fail_replace_flag = False
    original_save_project = test_db.save_project
    fail_project_once = True

    def fail_project_write(p):
        nonlocal fail_project_once
        if fail_project_once:
            fail_project_once = False
            raise RuntimeError("project write boom")
        return original_save_project(p)

    monkeypatch.setattr(test_db, "save_project", fail_project_write)
    with pytest.raises(RuntimeError, match="project write boom"):
        asyncio.run(test_manager.control("rb2-job", "retry-failed"))
    assert test_db.get_job("rb2-job").state == "partial"
    assert test_db.get_job("rb2-job").clips[1].state == "failed"


def test_retention_cleanup_cannot_acquire_lock_on_newly_retried_job(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """Stale retention listing must never acquire job_locks on a job that transitioned to queued via retry."""

    test_db, test_manager = _cluster(tmp_path)
    old_ts = "2020-01-01T00:00:00+00:00"
    _project(test_db, "ret-proj")
    job = Job(
        id="ret-job",
        project_id="ret-proj",
        mode="clip",
        style="funny",
        progress=100,
        state="partial",
        stage="complete",
        stage_label="1 clip ready",
        created_at=old_ts,
        updated_at=old_ts,
        clips=[
            Clip(id="c1", index=1, state="complete", start=0, end=10, duration=10, opening_line="c1", output_name="01.mp4"),
            Clip(id="c2", index=2, state="failed", start=10, end=20, duration=10, opening_line="c2", error="boom"),
        ],
        steps=[
            ProcessingStep(id="render", label="Render", status="complete", started_at=old_ts, completed_at=old_ts),
            ProcessingStep(id="verify", label="Verify", status="complete", started_at=old_ts, completed_at=old_ts),
            ProcessingStep(id="ready", label="Ready", status="complete", started_at=old_ts, completed_at=old_ts),
        ],
    )
    test_db.save_job(job, {})
    (tmp_path / "jobs" / "ret-job").mkdir(parents=True, exist_ok=True)

    stale_listing = [job.model_copy(deep=True)]
    monkeypatch.setattr(test_db, "list_jobs", lambda: stale_listing)

    lock_attempts: list[str] = []
    real_lock = test_manager.job_locks["ret-job"]

    class SpyLock:
        def acquire(self, *args, **kwargs):
            lock_attempts.append("acquire")
            return real_lock.acquire(*args, **kwargs)

        def release(self):
            return real_lock.release()

        def locked(self):
            return real_lock.locked()

    asyncio.run(test_manager.control("ret-job", "retry-failed"))
    assert test_db.get_job("ret-job").state == "queued"

    test_manager.job_locks["ret-job"] = SpyLock()  # type: ignore[assignment]
    pruned = test_manager.prune_retained_jobs()
    assert pruned == 0
    assert lock_attempts == []
    assert (tmp_path / "jobs" / "ret-job").is_dir()


def test_save_writes_merged_clip_metadata_into_state_json(tmp_path: Path) -> None:
    """state.json must include newer clip metadata merged by db.save_job()."""

    test_db, test_manager = _cluster(tmp_path)
    t = now_iso()
    _project(test_db, "meta-proj")
    base = Job(
        id="meta-job",
        project_id="meta-proj",
        mode="clip",
        style="funny",
        progress=100,
        state="partial",
        stage="complete",
        stage_label="1 clip ready",
        created_at=t,
        updated_at=t,
        clips=[
            Clip(id="c1", index=1, state="complete", start=0, end=10, duration=10, opening_line="c1", title="Old Title", output_name="01.mp4"),
        ],
        steps=[],
    )
    test_db.save_job(base, {})

    newer = base.model_copy(deep=True)
    newer.clips[0].title = "Newer Saved Title"
    newer.clips[0].youtube_metadata_revision = 2
    newer.clips[0].youtube_metadata_status = "generated"
    test_db.save_job(newer, {})

    # Worker saves its older in-memory snapshot; db.save_job merges newer metadata and state.json must match.
    stale_worker_copy = base.model_copy(deep=True)
    test_manager._save(stale_worker_copy)

    disk_payload = json.loads((tmp_path / "jobs" / "meta-job" / "state.json").read_text(encoding="utf-8"))
    assert disk_payload["clips"][0]["title"] == "Newer Saved Title"
    assert test_db.get_job("meta-job").clips[0].title == "Newer Saved Title"


def test_retry_rejects_running_ids_accepts_leftover_queued_ids_and_rolls_back_on_unexpected_enqueue_error(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """Retry rejects jobs still in _running_ids, accepts leftover _queued_ids (e.g. pause+resume), and rolls back on any enqueue exception."""

    test_db, test_manager = _cluster(tmp_path)
    t = now_iso()
    _project(test_db, "busy-proj")
    job = Job(
        id="busy-job",
        project_id="busy-proj",
        mode="clip",
        style="funny",
        progress=100,
        state="partial",
        stage="complete",
        stage_label="1 clip ready",
        created_at=t,
        updated_at=t,
        clips=[
            Clip(id="c1", index=1, state="complete", start=0, end=10, duration=10, opening_line="c1", output_name="01.mp4"),
            Clip(id="c2", index=2, state="failed", start=10, end=20, duration=10, opening_line="c2", error="boom"),
        ],
        steps=[
            ProcessingStep(id="render", label="Render", status="complete", started_at=t, completed_at=t),
            ProcessingStep(id="verify", label="Verify", status="complete", started_at=t, completed_at=t),
            ProcessingStep(id="ready", label="Ready", status="complete", started_at=t, completed_at=t),
        ],
    )
    test_db.save_job(job, {})

    test_manager._running_ids.add("busy-job")
    try:
        with pytest.raises(MediaError, match="still finishing"):
            asyncio.run(test_manager.control("busy-job", "retry-failed"))
        with pytest.raises(MediaError, match="still finishing"):
            asyncio.run(test_manager.retry_clip("busy-job", "c2"))
    finally:
        test_manager._running_ids.discard("busy-job")

    # A leftover queue entry (e.g. from pause+resume while a worker was active) must not block retry even when the queue is full.
    async def exercise_leftover_queued_entry() -> None:
        while not test_manager.queue.full():
            test_manager.queue.put_nowait("other-job")
        test_manager._queued_ids.add("busy-job")
        try:
            retried = await test_manager.control("busy-job", "retry-failed")
            assert retried.state == "queued"
            assert retried.clips[1].state == "queued"
        finally:
            test_manager._queued_ids.discard("busy-job")
            while not test_manager.queue.empty():
                test_manager.queue.get_nowait()

    asyncio.run(exercise_leftover_queued_entry())

    # Restore partial state and verify unexpected enqueue exceptions roll back cleanly.
    test_db.save_job(job, {})

    async def unexpected_enqueue_error(_job_id: str, *, tolerate_full: bool = False) -> None:
        raise RuntimeError("unexpected enqueue boom")

    monkeypatch.setattr(test_manager, "enqueue", unexpected_enqueue_error)
    with pytest.raises(RuntimeError, match="unexpected enqueue boom"):
        asyncio.run(test_manager.control("busy-job", "retry-failed"))
    assert test_db.get_job("busy-job").state == "partial"
    assert test_db.get_job("busy-job").clips[1].state == "failed"


def test_retry_clip_http_route_status_codes(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """POST /api/v1/jobs/{id}/clips/{clip_id}/retry maps missing job/clip to 404, invalid state to 409, and full queue to 429."""

    test_db, test_manager = _cluster(tmp_path)
    monkeypatch.setattr(app_module, "db", test_db)
    monkeypatch.setattr(app_module, "manager", test_manager)

    t = now_iso()
    _project(test_db, "http-proj")
    job = Job(
        id="http-job",
        project_id="http-proj",
        mode="clip",
        style="funny",
        progress=100,
        state="partial",
        stage="complete",
        stage_label="1 clip ready",
        created_at=t,
        updated_at=t,
        clips=[
            Clip(id="c1", index=1, state="complete", start=0, end=10, duration=10, opening_line="c1", output_name="01.mp4"),
            Clip(id="c2", index=2, state="failed", start=10, end=20, duration=10, opening_line="c2", error="boom"),
        ],
        steps=[
            ProcessingStep(id="render", label="Render", status="complete", started_at=t, completed_at=t),
            ProcessingStep(id="verify", label="Verify", status="complete", started_at=t, completed_at=t),
            ProcessingStep(id="ready", label="Ready", status="complete", started_at=t, completed_at=t),
        ],
    )
    test_db.save_job(job, {})

    client = TestClient(app_module.app)
    assert client.post("/api/v1/jobs/missing-job/clips/c2/retry").status_code == 404
    assert client.post("/api/v1/jobs/http-job/clips/missing-clip/retry").status_code == 404
    assert client.post("/api/v1/jobs/http-job/clips/c1/retry").status_code == 409

    async def raise_queue_full(_job_id: str, *, tolerate_full: bool = False) -> None:
        raise QueueFullError("queue full")

    monkeypatch.setattr(test_manager, "enqueue", raise_queue_full)
    assert client.post("/api/v1/jobs/http-job/clips/c2/retry").status_code == 429
    assert test_db.get_job("http-job").state == "partial"

    cancelled = test_db.get_job("http-job")
    assert cancelled is not None
    cancelled.state = "cancelled_kept"
    test_db.save_job(cancelled, {})
    assert client.post("/api/v1/jobs/http-job/clips/c2/retry").status_code == 409


def test_transient_rollback_db_failure_propagates_and_recovers_on_next_retry(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """If SQLite fails during enqueue rollback, the error propagates and the next retry reconciles instead of stranding."""

    test_db, test_manager = _cluster(tmp_path)
    job_ts = "2026-01-01T00:00:00+00:00"
    later_project_ts = "2026-02-01T00:00:00+00:00"
    _project(test_db, "trb-proj")
    proj = test_db.get_project("trb-proj")
    assert proj is not None
    proj.state = "partial"
    proj.latest_job_id = "trb-job"
    proj.updated_at = later_project_ts
    test_db.save_project(proj)

    job = Job(
        id="trb-job",
        project_id="trb-proj",
        mode="clip",
        style="funny",
        progress=100,
        state="partial",
        stage="complete",
        stage_label="1 clip ready",
        created_at=job_ts,
        updated_at=job_ts,
        clips=[
            Clip(id="c1", index=1, state="complete", start=0, end=10, duration=10, opening_line="c1", output_name="01.mp4"),
            Clip(id="c2", index=2, state="failed", start=10, end=20, duration=10, opening_line="c2", error="boom"),
        ],
        steps=[
            ProcessingStep(id="render", label="Render", status="complete", started_at=job_ts, completed_at=job_ts),
            ProcessingStep(id="verify", label="Verify", status="complete", started_at=job_ts, completed_at=job_ts),
            ProcessingStep(id="ready", label="Ready", status="complete", started_at=job_ts, completed_at=job_ts),
        ],
    )
    test_db.save_job(job, {})

    # 1. Verify project's own updated_at is preserved on state.json rollback (not rolled back to job.updated_at).
    real_replace = jobs_module.os.replace
    monkeypatch.setattr(jobs_module.os, "replace", lambda _s, _d: (_ for _ in ()).throw(OSError("disk full")))
    with pytest.raises(OSError, match="disk full"):
        asyncio.run(test_manager.control("trb-job", "retry-failed"))
    monkeypatch.setattr(jobs_module.os, "replace", real_replace)
    restored_proj = test_db.get_project("trb-proj")
    assert restored_proj is not None
    assert restored_proj.state == "partial"
    assert restored_proj.updated_at == later_project_ts

    # 2. Inject enqueue failure followed by a single transient SQLite write failure during rollback (both bulk & single-clip).
    real_save_job = test_db.save_job
    fail_next_rollback_write = False

    def flaky_save_job(j, private=None):
        nonlocal fail_next_rollback_write
        if fail_next_rollback_write and j.state == "partial":
            fail_next_rollback_write = False
            raise RuntimeError("transient sqlite locked")
        return real_save_job(j, private)

    async def fail_enqueue_once(_job_id: str, *, tolerate_full: bool = False) -> None:
        nonlocal fail_next_rollback_write
        fail_next_rollback_write = True
        raise QueueFullError("queue full")

    monkeypatch.setattr(test_db, "save_job", flaky_save_job)
    monkeypatch.setattr(test_manager, "enqueue", fail_enqueue_once)

    with pytest.raises(RuntimeError, match="transient sqlite locked"):
        asyncio.run(test_manager.control("trb-job", "retry-failed"))
    # SQLite briefly stayed queued because rollback write failed, and caller was notified.
    assert test_db.get_job("trb-job").state == "queued"

    # Once SQLite and queue recover, UI read endpoints reconcile the deferred rollback so Retry controls reappear.
    monkeypatch.setattr(app_module, "db", test_db)
    monkeypatch.setattr(app_module, "manager", test_manager)
    client = TestClient(app_module.app)
    fetched = client.get("/api/v1/jobs/trb-job")
    assert fetched.status_code == 200
    assert fetched.json()["state"] == "partial"
    assert test_db.get_project("trb-proj").state == "partial"
    assert test_db.get_project("trb-proj").updated_at == later_project_ts

    # 3. Transient project rollback write failure keeps the pending entry until a subsequent read reconciles project state too.
    real_save_project = test_db.save_project
    fail_project_rollback_once = False

    def flaky_save_project(p):
        nonlocal fail_project_rollback_once
        if fail_project_rollback_once and p.state == "partial":
            fail_project_rollback_once = False
            raise RuntimeError("transient project sqlite locked")
        return real_save_project(p)

    async def fail_enqueue_project_rb(_job_id: str, *, tolerate_full: bool = False) -> None:
        nonlocal fail_project_rollback_once
        fail_project_rollback_once = True
        raise QueueFullError("queue full")

    monkeypatch.setattr(test_db, "save_project", flaky_save_project)
    monkeypatch.setattr(test_manager, "enqueue", fail_enqueue_project_rb)
    with pytest.raises(RuntimeError, match="transient project sqlite locked"):
        asyncio.run(test_manager.control("trb-job", "retry-failed"))
    # Job rolled back, project stayed queued until the next list/get read reconciles it.
    assert test_db.get_job("trb-job").state == "partial"
    assert test_db.get_project("trb-proj").state == "queued"

    listed = client.get("/api/v1/jobs")
    assert listed.status_code == 200
    assert test_db.get_project("trb-proj").state == "partial"
    assert test_db.get_project("trb-proj").updated_at == later_project_ts

    # 4. Subsequent retry succeeds cleanly once queue accepts it.
    async def accept_enqueue(_job_id: str, *, tolerate_full: bool = False) -> None:
        return None

    monkeypatch.setattr(test_manager, "enqueue", accept_enqueue)
    retried = asyncio.run(test_manager.retry_clip("trb-job", "c2"))
    assert retried.state == "queued"
    assert retried.clips[1].state == "queued"


def test_list_jobs_sets_can_retry_import_for_failed_import_without_download_progress(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """GET /api/v1/jobs must populate canRetryImport for failed imports even before downloadProgress exists."""

    test_db, test_manager = _cluster(tmp_path)
    monkeypatch.setattr(app_module, "db", test_db)
    monkeypatch.setattr(app_module, "manager", test_manager)

    t = now_iso()
    _project(test_db, "imp-proj")
    job = Job(
        id="imp-job",
        project_id="imp-proj",
        mode="clip",
        style="funny",
        source_profile="music",
        progress=0,
        state="failed",
        stage="music_track",
        stage_label="Background song download failed",
        error="yt-dlp failed to start",
        created_at=t,
        updated_at=t,
        clips=[],
        steps=[],
    )
    test_db.save_job(job, {"music_track_url": "https://www.youtube.com/watch?v=dQw4w9WgXcQ"})

    client = TestClient(app_module.app)
    # List polling must never call get_job_private (which deserializes large transcripts).
    monkeypatch.setattr(test_db, "get_job_private", lambda _jid: (_ for _ in ()).throw(AssertionError("list_jobs must not parse full private_payload")))
    listed = client.get("/api/v1/jobs")
    assert listed.status_code == 200
    row = next(item for item in listed.json() if item["id"] == "imp-job")
    assert row["canRetryImport"] is True


def test_deferred_project_rollback_does_not_overwrite_newer_job_or_lock_scheduled_job(tmp_path: Path) -> None:
    """Reconciling a pending project-only rollback must not clobber a newer non-queued job or lock a queued job."""

    test_db, test_manager = _cluster(tmp_path)
    t1 = "2026-01-01T00:00:00+00:00"
    t2 = "2026-02-01T00:00:00+00:00"
    _project(test_db, "proj-only")
    proj = test_db.get_project("proj-only")
    assert proj is not None
    proj.state = "partial"
    proj.latest_job_id = "job-only"
    proj.updated_at = t1
    prev_proj = proj.model_copy(deep=True)
    proj.state = "queued"
    proj.updated_at = t2
    test_db.save_project(proj)

    old_job = Job(
        id="job-only",
        project_id="proj-only",
        mode="clip",
        style="funny",
        progress=100,
        state="partial",
        stage="complete",
        stage_label="Old label",
        created_at=t1,
        updated_at=t1,
        clips=[],
        steps=[],
    )
    newer_job = old_job.model_copy(update={"stage_label": "Newer label", "updated_at": t2})
    test_db.save_job(newer_job, {})

    test_manager._pending_retry_rollbacks["job-only"] = (old_job, prev_proj)
    test_manager.reconcile_pending_retry_rollbacks("job-only")

    # Project state was restored while the newer non-queued job snapshot was preserved.
    assert test_db.get_project("proj-only").state == "partial"
    assert test_db.get_project("proj-only").updated_at == t1
    assert test_db.get_job("job-only").stage_label == "Newer label"
    assert test_db.get_job("job-only").updated_at == t2
    assert "job-only" not in test_manager._pending_retry_rollbacks

    # Scheduled jobs must be skipped before acquiring job_locks.
    lock_attempts: list[str] = []
    real_lock = test_manager.job_locks["job-only"]

    class SpyLock:
        def acquire(self, *args, **kwargs):
            lock_attempts.append("acquire")
            return real_lock.acquire(*args, **kwargs)

        def release(self):
            return real_lock.release()

    test_manager.job_locks["job-only"] = SpyLock()  # type: ignore[assignment]
    test_manager._pending_retry_rollbacks["job-only"] = (old_job, prev_proj)
    test_manager._queued_ids.add("job-only")
    try:
        test_manager.reconcile_pending_retry_rollbacks("job-only")
    finally:
        test_manager._queued_ids.discard("job-only")
    assert lock_attempts == []
    assert "job-only" not in test_manager._pending_retry_rollbacks
