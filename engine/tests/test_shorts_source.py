from __future__ import annotations

import math

import pytest
from pydantic import ValidationError

from engine.models import ShortsJobInput
from engine.media import MediaError, _append_text_overlays, _shorts_grade_filter


@pytest.mark.parametrize("aspect", ["9:16", "16:9", "1:1", "4:5"])
def test_shorts_json_request_accepts_blank_end_and_camel_case_fields(aspect: str) -> None:
    value = ShortsJobInput.model_validate({"assetId": "asset-1", "start": 0, "aspectRatio": aspect})
    assert value.asset_id == "asset-1"
    assert value.end is None
    assert value.aspect_ratio == aspect
    assert value.model_dump(by_alias=True)["aspectRatio"] == aspect


@pytest.mark.parametrize("payload", [
    {"assetId": "asset-1", "start": 2, "end": 2},
    {"assetId": "asset-1", "start": 3, "end": 2},
    {"assetId": "asset-1", "start": 0, "aspectRatio": "3:2"},
    {"assetId": "asset-1", "start": 0, "unexpected": True},
])
def test_shorts_json_request_rejects_invalid_bounds_and_contract_fields(payload) -> None:
    with pytest.raises(ValidationError):
        ShortsJobInput.model_validate(payload)


@pytest.mark.parametrize("payload", [
    {"assetId": "asset-1", "start": -1},
    {"assetId": "asset-1", "start": math.nan},
    {"assetId": "asset-1", "start": 4, "end": 4},
    {"assetId": "asset-1", "start": 4, "end": math.inf},
    {"assetId": "", "start": 0},
])
def test_shorts_json_request_rejects_invalid_trim_values(payload) -> None:
    with pytest.raises(ValidationError):
        ShortsJobInput.model_validate(payload)


@pytest.mark.parametrize("preset", ["none", "warm", "cool", "black_white", "tint"])
def test_shorts_render_look_settings_validate(preset: str) -> None:
    value = ShortsJobInput.model_validate({
        "assetId": "asset-1", "start": 0, "filterPreset": preset,
        "filterIntensity": 0.65, "tintColor": "#a1B2c3", "tintOpacity": 42,
    })
    assert value.filter_preset == preset
    assert value.filter_intensity == 0.65
    assert value.tint_color == "#a1B2c3"
    assert value.tint_opacity == 42


@pytest.mark.parametrize("payload", [
    {"filterPreset": "sepia"},
    {"filterIntensity": -0.01},
    {"filterIntensity": 1.01},
    {"tintColor": "red"},
    {"tintOpacity": 101},
    {"textOverlays": [{"id": "x", "text": "bad", "x": 1.01}]},
    {"textOverlays": [{"id": "x", "text": "bad", "duration": 0}]},
])
def test_shorts_render_settings_reject_out_of_contract_values(payload) -> None:
    with pytest.raises(ValidationError):
        ShortsJobInput.model_validate({"assetId": "asset-1", "start": 0, **payload})


@pytest.mark.parametrize(("preset", "expected"), [
    ("warm", "colorbalance=rs=0.025:gs=0.007:bs=-0.015"),
    ("cool", "colorbalance=rs=-0.015:gs=0.005:bs=0.025"),
    ("black_white", "hue=s=0.500"),
    ("tint", "colorbalance=rm=0.1073:gm=0.0132:bm=-0.0533:pl=1"),
])
def test_shorts_look_filters_apply_selected_intensity(preset: str, expected: str) -> None:
    assert _shorts_grade_filter(preset, 0.5, "#d58a55", 20) == expected


def test_text_overlay_ass_escaping_position_timing_and_bounds(tmp_path) -> None:
    ass = tmp_path / "overlays.ass"
    ass.write_text("[Events]\n", encoding="utf-8")
    _append_text_overlays(ass, [{
        "text": "{hello} \\\\ world\nsecond line", "start": 0.5, "duration": 2,
        "x": 0.25, "y": 0.75, "size": 48, "color": "#12aBcD",
    }], duration=3, width=1080, height=1920)
    content = ass.read_text(encoding="utf-8")
    assert "Dialogue: 30,0:00:00.50,0:00:02.50,Caption" in content
    assert r"{\an5\pos(270,1440)\fs48\1c&HcDaB12&\bord2\shad1}" in content
    assert r"\{hello\}" in content
    assert r"\\ world\Nsecond line" in content


def test_text_overlay_ass_rejects_times_outside_trimmed_output(tmp_path) -> None:
    ass = tmp_path / "overlays.ass"
    ass.write_text("[Events]\n", encoding="utf-8")
    with pytest.raises(MediaError, match="fit inside the trimmed output"):
        _append_text_overlays(ass, [{"text": "Too late", "start": 2.5, "duration": 1}], duration=3, width=1080, height=1920)


def test_caption_rerender_preserves_shorts_editor_audio_filter_and_text_overlays(tmp_path, monkeypatch) -> None:
    from dataclasses import replace
    import engine.jobs as jobs_module
    import engine.media as media_module
    from engine.config import settings as base_settings
    from engine.database import Database
    from engine.jobs import JobManager
    from engine.library import LibraryRules
    from engine.models import Clip, Job, Project
    from engine.providers import ProfileService
    from engine.security import SecretVault

    settings = replace(base_settings, data_path=tmp_path)
    settings.prepare()
    db = Database(settings.data_path / "s6-cut.sqlite3")
    rules = LibraryRules(db, settings.data_path / "library")
    profiles = ProfileService(db, SecretVault(settings.data_path / "secrets" / "instance.key"))
    manager = JobManager(db, rules, profiles, settings)

    source = settings.data_path / "jobs" / "job-shorts" / "source" / "source.mp4"
    source.parent.mkdir(parents=True, exist_ok=True)
    source.write_bytes(b"fake-source-video")

    project = Project(
        id="proj-shorts", name="Shorts edit", mode="clip", style="educational",
        state="queued", source_name="source.mp4", source_kind="upload",
        requested_count=1, latest_job_id="job-shorts",
    )
    clip = Clip(
        id="clip-shorts-1", index=1, state="complete", start=2.0, end=12.0, duration=10.0,
        opening_line="Shorts Editor cut", output_name="01-cut.mp4", caption_revision=1,
    )
    job = Job(
        id="job-shorts", project_id="proj-shorts", mode="clip", state="queued",
        stage="render", stage_label="Caption revision 1 queued", progress=0,
        style="educational", processing_mode="smart", burn_subtitles=True,
        clips=[clip], total_items=1, steps=manager._smart_steps(),
    )
    overlays = [{"id": "t1", "text": "Stay tuned", "color": "#ffffff", "size": 48, "x": 0.5, "y": 0.2, "start": 0.5, "duration": 2.0}]
    private = {
        "source_path": str(source),
        "source_metadata": {"duration": 20.0, "width": 1080, "height": 1920, "audio": True, "rotation": 0},
        "aspect_ratio": "9:16",
        "burn_subtitles": True,
        "muted": True,
        "volume": 0.45,
        "filter_preset": "warm",
        "filter_intensity": 0.75,
        "tint_color": "#112233",
        "tint_opacity": 35,
        "text_overlays": overlays,
        "caption_overrides": {
            clip.id: {"revision": 1, "cues": [{"id": "c1", "start": 0.0, "end": 2.0, "text": "Reviewed line", "confidence": 0.95}]},
        },
        "caption_rerender": {
            "clip_id": clip.id, "revision": 1, "run_id": "run-shorts-1",
            "previous_state": "complete", "previous_error": None,
        },
    }
    db.save_project(project)
    db.save_job(job, private)

    captured: dict[str, object] = {}

    def fake_probe(_path, _settings, **_kwargs):
        return {"duration": 10.0, "width": 1080, "height": 1920, "audio": True, "rotation": 0}

    def fake_render_fast_clip(
        _source, output, *, muted=False, volume=1.0, filter_preset="none",
        filter_intensity=1.0, tint_color="#d58a55", tint_opacity=0, text_overlays=None, **kwargs
    ):
        captured.update({
            "muted": muted,
            "volume": volume,
            "filter_preset": filter_preset,
            "filter_intensity": filter_intensity,
            "tint_color": tint_color,
            "tint_opacity": tint_opacity,
            "text_overlays": text_overlays,
        })
        output.parent.mkdir(parents=True, exist_ok=True)
        output.write_bytes(b"rerendered-mp4")

    monkeypatch.setattr(jobs_module, "probe", fake_probe)
    monkeypatch.setattr(media_module, "probe", fake_probe)
    monkeypatch.setattr(media_module, "render_fast_clip", fake_render_fast_clip)

    manager._process(job.id)

    assert captured == {
        "muted": True,
        "volume": 0.45,
        "filter_preset": "warm",
        "filter_intensity": 0.75,
        "tint_color": "#112233",
        "tint_opacity": 35,
        "text_overlays": overlays,
    }

