from __future__ import annotations

import asyncio
from pathlib import Path

import pytest

from engine import media as media_module
from engine.media import MediaError

from engine.tests.test_steps import _clip_job, _cluster, _fake_plan, _fake_probe, _fake_render


def test_retry_failed_does_not_clobber_completed_checkpoint_when_worker_finishes_during_enqueue(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """retry-failed must not persist a stale queued snapshot after enqueue runs the worker."""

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

    async def enqueue_runs_worker_immediately(job_id: str, *, tolerate_full: bool = False) -> None:
        test_manager._process(job_id)

    monkeypatch.setattr(test_manager, "enqueue", enqueue_runs_worker_immediately)

    result = asyncio.run(test_manager.control("retry-race", "retry-failed"))
    final = test_db.get_job("retry-race")
    assert final is not None
    assert final.state == "complete", (result.state, final.state, [c.state for c in final.clips])
    assert all(clip.state == "complete" for clip in final.clips)