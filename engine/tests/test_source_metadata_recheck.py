from __future__ import annotations

import asyncio
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest

from engine import media as media_module
from engine.config import Settings
from engine.media import MediaError, render_clip, render_fast_clip
from engine.tests.test_steps import _clip_job, _cluster, _fake_render, _fake_render_clip


def _source_probe(duration: float, calls: list[tuple[Path, int]]) -> Any:
    def fake_probe(path: Path, settings: Settings, *, max_seconds: int | None = None) -> dict[str, Any]:
        limit = settings.max_source_seconds if max_seconds is None else max_seconds
        if "clips" not in path.parts:
            calls.append((path, limit))
            if duration > limit:
                raise MediaError(f"Video exceeds the {limit}-second limit; choose Long form")
            return {"duration": duration, "width": 1920, "height": 1080, "audio": True, "rotation": 0}
        return {"duration": 10.0, "width": 1920, "height": 1080, "audio": True, "rotation": 0}

    return fake_probe


def _prepare_long_job(db, job_id: str, project_id: str, source: Path, *, mode: str, batch_mode: str = "standard", saved_metadata: dict[str, Any] | None = None) -> None:
    _clip_job(db, job_id, project_id, mode=mode, source=source, count=1)
    job = db.get_job(job_id)
    private = db.get_job_private(job_id)
    job.content_format = "long"
    job.batch_mode = batch_mode
    private.update(content_format="long", batch_mode=batch_mode, min_duration=10, max_duration=20)
    if saved_metadata is not None:
        private["source_metadata"] = saved_metadata
    db.save_job(job, private)


@pytest.mark.parametrize(("batch_mode", "mode"), [("standard", "fast"), ("high_volume", "smart")])
def test_long_form_job_probes_source_with_long_limit(monkeypatch: pytest.MonkeyPatch, tmp_path: Path, batch_mode: str, mode: str) -> None:
    db, manager = _cluster(tmp_path)
    manager.settings = replace(manager.settings, max_source_seconds=60, max_long_source_seconds=600)
    source = tmp_path / "long.mp4"
    source.write_bytes(b"fixture")
    calls: list[tuple[Path, int]] = []
    monkeypatch.setattr("engine.jobs.probe", _source_probe(300.0, calls))
    monkeypatch.setattr(media_module, "extract_audio_16k", lambda *_args, **_kwargs: tmp_path / "audio.wav")
    monkeypatch.setattr(media_module, "is_whisper_model_cached", lambda *_args, **_kwargs: True)
    monkeypatch.setattr(media_module, "transcribe", lambda *_args, **_kwargs: {
        "language": "en",
        "words": [{"text": f"word{i}", "start": i * 0.5, "end": i * 0.5 + 0.4, "confidence": 0.9} for i in range(180)],
        "segments": [],
    })
    monkeypatch.setattr("engine.jobs.render_clip", _fake_render_clip)
    monkeypatch.setattr(media_module, "render_fast_clip", _fake_render)
    _prepare_long_job(db, "long", "long-project", source, mode=mode, batch_mode=batch_mode)

    manager._process("long")

    result = db.get_job("long")
    assert result.state == "complete", result.error
    assert calls and {limit for probed_path, limit in calls if probed_path == source} == {600}
    assert any(clip.state == "complete" for clip in result.clips)


@pytest.mark.parametrize("bad_duration", [float("inf"), float("nan"), 0, -1, None, "broken", "missing"])
@pytest.mark.parametrize(("batch_mode", "mode"), [("standard", "fast"), ("high_volume", "smart")])
def test_invalid_saved_source_duration_is_rechecked(monkeypatch: pytest.MonkeyPatch, tmp_path: Path, bad_duration: object, batch_mode: str, mode: str) -> None:
    db, manager = _cluster(tmp_path)
    source = tmp_path / "source.mp4"
    source.write_bytes(b"fixture")
    calls: list[tuple[Path, int]] = []
    monkeypatch.setattr("engine.jobs.probe", _source_probe(100.0, calls))
    monkeypatch.setattr(media_module, "extract_audio_16k", lambda *_args, **_kwargs: tmp_path / "audio.wav")
    monkeypatch.setattr(media_module, "is_whisper_model_cached", lambda *_args, **_kwargs: True)
    monkeypatch.setattr(media_module, "transcribe", lambda *_args, **_kwargs: {
        "language": "en",
        "words": [{"text": f"word{i}", "start": i * 0.5, "end": i * 0.5 + 0.4, "confidence": 0.9} for i in range(180)],
        "segments": [],
    })
    monkeypatch.setattr("engine.jobs.render_clip", _fake_render_clip)
    monkeypatch.setattr(media_module, "render_fast_clip", _fake_render)
    metadata = {"width": 1920, "height": 1080, "audio": True}
    if bad_duration != "missing":
        metadata["duration"] = bad_duration
    _prepare_long_job(db, "invalid", "invalid-project", source, mode=mode, batch_mode=batch_mode, saved_metadata=metadata)
    private = db.get_job_private("invalid")
    private["effective_target"] = 1
    db.save_job(db.get_job("invalid"), private)

    manager._process("invalid")

    result = db.get_job("invalid")
    saved = db.get_job_private("invalid")["source_metadata"]
    assert result.state == "complete", result.error
    assert saved["duration"] == 100.0
    assert sum(probed_path == source for probed_path, _limit in calls) >= 1


def test_valid_saved_source_metadata_does_not_probe_again(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    db, manager = _cluster(tmp_path)
    source = tmp_path / "source.mp4"
    source.write_bytes(b"fixture")
    calls: list[tuple[Path, int]] = []
    monkeypatch.setattr("engine.jobs.probe", _source_probe(100.0, calls))
    monkeypatch.setattr(media_module, "render_fast_clip", _fake_render)
    _prepare_long_job(db, "saved", "saved-project", source, mode="fast", saved_metadata={"duration": 100.0, "width": 1920, "height": 1080, "audio": True})

    manager._process("saved")

    result = db.get_job("saved")
    assert result.state == "complete", result.error
    assert not any(probed_path == source for probed_path, _limit in calls)


def test_short_source_over_limit_keeps_existing_error(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    db, manager = _cluster(tmp_path)
    manager.settings = replace(manager.settings, max_source_seconds=60, max_long_source_seconds=600)
    source = tmp_path / "short.mp4"
    source.write_bytes(b"fixture")
    calls: list[tuple[Path, int]] = []
    monkeypatch.setattr("engine.jobs.probe", _source_probe(100.0, calls))
    _clip_job(db, "short", "short-project", mode="fast", source=source, count=1)

    manager._process("short")

    result = db.get_job("short")
    assert result.state == "failed"
    assert result.error == "Video exceeds the 60-second limit; choose Long form"


@pytest.mark.parametrize("renderer", [render_clip, render_fast_clip])
@pytest.mark.parametrize(("content_format", "expected_limit"), [("long", 600), (None, None)])
def test_renderers_pass_content_format_source_limit(monkeypatch: pytest.MonkeyPatch, tmp_path: Path, renderer, content_format: str | None, expected_limit: int | None) -> None:
    source = tmp_path / "source.mp4"
    source.write_bytes(b"fixture")
    settings = replace(Settings.from_env(), max_source_seconds=60, max_long_source_seconds=600)
    calls: list[int | None] = []

    def capture_probe(_path: Path, _settings: Settings, *, max_seconds: int | None = None) -> dict[str, Any]:
        calls.append(max_seconds)
        raise MediaError("stop after capturing source limit")

    monkeypatch.setattr(media_module, "probe", capture_probe)
    with pytest.raises(MediaError, match="stop after capturing"):
        if renderer is render_fast_clip:
            renderer(source, tmp_path / "output.mp4", start=0, end=10, aspect="16:9", settings=settings, has_audio=True, content_format=content_format)
        else:
            renderer(source, tmp_path / "output.mp4", start=0, end=10, aspect="16:9", words=[], visuals=[], overlays=[], settings=settings, has_audio=True, content_format=content_format)
    assert calls == [expected_limit]


def test_failed_long_form_job_can_retry_after_source_metadata_recheck(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    db, manager = _cluster(tmp_path)
    manager.settings = replace(manager.settings, max_source_seconds=60, max_long_source_seconds=600)
    source = tmp_path / "retry.mp4"
    source.write_bytes(b"fixture")
    calls: list[tuple[Path, int]] = []
    probe = _source_probe(300.0, calls)

    failed_once = False

    def fail_first(path: Path, settings: Settings, *, max_seconds: int | None = None) -> dict[str, Any]:
        nonlocal failed_once
        if path == source and not failed_once:
            failed_once = True
            raise MediaError("Video exceeds the 60-second limit; choose Long form")
        return probe(path, settings, max_seconds=max_seconds)

    monkeypatch.setattr("engine.jobs.probe", fail_first)
    monkeypatch.setattr(media_module, "render_fast_clip", _fake_render)
    _prepare_long_job(db, "retry", "retry-project", source, mode="fast", saved_metadata={"duration": "broken"})
    manager._process("retry")
    assert db.get_job("retry").state == "failed"

    async def avoid_background_worker(_job_id: str) -> None:
        return None

    monkeypatch.setattr(manager, "enqueue", avoid_background_worker)
    asyncio.run(manager.control("retry", "retry-failed"))
    manager._process("retry")

    result = db.get_job("retry")
    assert result.state == "complete", result.error
