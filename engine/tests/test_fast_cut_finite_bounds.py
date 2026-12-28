from __future__ import annotations

import math
from pathlib import Path
from typing import Any

import pytest

from engine import media as media_module
from engine.config import Settings
from engine.media import MediaError
from engine.models import Clip, Job
from engine.tests.test_fast_mode import _cluster


def _fast_clip_job(tmp_path: Path, *, clips: list[Clip]) -> tuple[Job, dict[str, Any], Path]:
    source = tmp_path / "finite-source.mp4"
    source.write_bytes(b"fixture")
    job = Job(
        id="finite-window",
        project_id="finite-project",
        mode="clip",
        processing_mode="fast",
        state="queued",
        stage="queued",
        stage_label="Queued",
        progress=0,
        style="educational",
        clips=clips,
    )
    private: dict[str, Any] = {
        "source_path": str(source),
        "count": len(clips),
        "min_duration": 10,
        "max_duration": 30,
        "aspect_ratio": "9:16",
        "processing_mode": "fast",
        "source_metadata": {
            "duration": 100.0,
            "width": 1080,
            "height": 1920,
            "video_codec": "h264",
            "audio": False,
            "audio_codec": None,
            "rotation": 0,
            "sample_aspect_ratio": 1.0,
        },
    }
    return job, private, source


@pytest.mark.parametrize(
    "start,end",
    [
        (float("nan"), 20.0),
        (10.0, float("nan")),
        (float("inf"), 30.0),
    ],
)
def test_fast_cut_rejects_non_finite_persisted_windows(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    start: float,
    end: float,
) -> None:
    test_db, test_manager = _cluster(tmp_path)
    render_calls: list[float] = []

    def forbid_render(*_args, **kwargs) -> None:
        render_calls.append(kwargs.get("start", -1.0))

    monkeypatch.setattr(media_module, "render_fast_clip", forbid_render)
    clip = Clip(
        id="finite-check",
        index=1,
        state="queued",
        start=10.0,
        end=20.0,
        duration=10.0,
        opening_line="Cut 01",
    )
    job, private, source = _fast_clip_job(tmp_path, clips=[clip])
    test_db.save_job(job, private)
    object.__setattr__(clip, "start", start)
    object.__setattr__(clip, "end", end)
    object.__setattr__(clip, "duration", end - start if math.isfinite(end - start) else 10.0)
    object.__setattr__(job, "clips", [clip])
    monkeypatch.setattr(test_manager, "_source", lambda *_args, **__: source)
    monkeypatch.setattr(test_manager, "_cooperate", lambda *_args, **_kwargs: True)
    monkeypatch.setattr(test_manager, "_save", lambda *_args, **_kwargs: None)

    with pytest.raises(MediaError, match="non-finite"):
        test_manager._process_clip_fast(job, private)

    assert render_calls == []


def test_fast_cut_rejects_non_finite_trim_bounds(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    test_db, test_manager = _cluster(tmp_path)
    render_calls: list[float] = []
    monkeypatch.setattr(media_module, "render_fast_clip", lambda *_a, **kw: render_calls.append(kw.get("start", -1.0)))
    clip = Clip(
        id="trim-check",
        index=1,
        state="queued",
        start=0.0,
        end=10.0,
        duration=10.0,
        opening_line="Cut 01",
    )
    job, private, source = _fast_clip_job(tmp_path, clips=[clip])
    test_db.save_job(job, private)
    private["trim_start"] = float("nan")
    monkeypatch.setattr(test_manager, "_source", lambda *_args, **__: source)
    monkeypatch.setattr(test_manager, "_cooperate", lambda *_args, **_kwargs: True)
    monkeypatch.setattr(test_manager, "_save", lambda *_args, **_kwargs: None)

    with pytest.raises(MediaError, match="non-finite|trim"):
        test_manager._process_clip_fast(job, private)

    assert render_calls == []