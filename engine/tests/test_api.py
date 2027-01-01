from __future__ import annotations

from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi import HTTPException
from fastapi.testclient import TestClient

from engine.app import _project_name, app, db, settings, signer
from engine.models import Asset, AssetUpdate


client = TestClient(app)


def test_asset_star_update_is_optional_boolean_and_rejects_null() -> None:
    assert "starred" not in AssetUpdate().model_dump(exclude_unset=True)
    with pytest.raises(ValueError):
        AssetUpdate.model_validate({"starred": None})


def test_library_asset_star_can_be_updated_without_clobbering_other_fields(monkeypatch) -> None:
    from engine import app as app_module

    asset = Asset(id="star-api", title="Star test", filename="star.mp4", media_type="video/mp4", content_hash="star-hash")
    saved = {}
    monkeypatch.setattr(app_module.db, "get_asset", lambda _id: asset)
    monkeypatch.setattr(app_module.db, "save_asset", lambda next_asset: saved.update(asset=next_asset))
    response = client.put("/api/v1/library/assets/star-api", json={"starred": True})
    assert response.status_code == 200, response.text
    assert response.json()["starred"] is True
    assert saved["asset"].title == "Star test"
    assert client.put("/api/v1/library/assets/star-api", json={"starred": None}).status_code == 422


@pytest.fixture(autouse=True)
def reset_creation_rate_limit() -> None:
    from engine import app as app_module

    app_module.creation_times.clear()


@pytest.mark.parametrize(
    ("batch_mode", "count"),
    [("standard", "31"), ("standard", "0"), ("high_volume", "0"), ("high_volume", "501"), ("high_volume", "1.5"), ("high_volume", "not-an-integer")],
)
def test_clip_api_rejects_count_outside_opted_in_integer_limits(batch_mode, count) -> None:
    response = client.post("/api/v1/jobs/clip", data={
        "url": "https://www.youtube.com/watch?v=fixture", "batch_mode": batch_mode, "count": count,
    })
    assert response.status_code == 422


def test_library_video_overlays_default_off_and_persist_explicit_job_opt_in(monkeypatch) -> None:
    from engine import app as app_module

    saved: dict[str, object] = {}
    monkeypatch.setattr(app_module, "validate_youtube_url", lambda value: value)
    monkeypatch.setattr(app_module.profiles, "smart_available", lambda: True)
    monkeypatch.setattr(app_module.db, "save_project", lambda project: saved.update(project=project))
    monkeypatch.setattr(app_module.db, "save_job", lambda job, private=None: saved.update(job=job, private=private))

    async def enqueue(_: str) -> None:
        return None

    monkeypatch.setattr(app_module.manager, "enqueue", enqueue)
    base = {"url": "https://www.youtube.com/watch?v=fixture", "processing_mode": "smart", "count": "2"}

    response = client.post("/api/v1/jobs/clip", data=base)
    assert response.status_code == 202, response.text
    assert response.json()["job"]["libraryOverlaysEnabled"] is False
    assert saved["private"]["library_overlays_enabled"] is False

    response = client.post("/api/v1/jobs/clip", data={**base, "library_overlays_enabled": "true"})
    assert response.status_code == 202, response.text
    assert response.json()["job"]["libraryOverlaysEnabled"] is True
    assert saved["private"]["library_overlays_enabled"] is True


def test_library_video_overlays_default_off_and_persist_explicit_job_opt_in(monkeypatch) -> None:
    from engine import app as app_module

    saved: dict[str, object] = {}
    monkeypatch.setattr(app_module, "validate_youtube_url", lambda value: value)
    monkeypatch.setattr(app_module.profiles, "smart_available", lambda: True)
    monkeypatch.setattr(app_module.db, "save_project", lambda project: saved.update(project=project))
    monkeypatch.setattr(app_module.db, "save_job", lambda job, private=None: saved.update(job=job, private=private))

    async def enqueue(_: str) -> None:
        return None

    monkeypatch.setattr(app_module.manager, "enqueue", enqueue)
    base = {"url": "https://www.youtube.com/watch?v=fixture", "processing_mode": "smart", "count": "2"}

    response = client.post("/api/v1/jobs/clip", data=base)
    assert response.status_code == 202, response.text
    assert response.json()["job"]["libraryOverlaysEnabled"] is False
    assert saved["private"]["library_overlays_enabled"] is False

    response = client.post("/api/v1/jobs/clip", data={**base, "library_overlays_enabled": "true"})
    assert response.status_code == 202, response.text
    assert response.json()["job"]["libraryOverlaysEnabled"] is True
    assert saved["private"]["library_overlays_enabled"] is True


def test_hook_text_is_opt_in_and_adds_only_an_enabled_job_step(monkeypatch) -> None:
    from engine import app as app_module

    saved: dict[str, object] = {}
    monkeypatch.setattr(app_module, "validate_youtube_url", lambda value: value)
    monkeypatch.setattr(app_module.profiles, "smart_available", lambda: True)
    monkeypatch.setattr(app_module.db, "save_project", lambda project: saved.update(project=project))
    monkeypatch.setattr(app_module.db, "save_job", lambda job, private=None: saved.update(job=job, private=private))
    provider_calls = 0

    async def hook_provider(*_args, **_kwargs):
        nonlocal provider_calls
        provider_calls += 1
        raise AssertionError("disabled hooks must never call the provider")

    monkeypatch.setattr(app_module.profiles, "openrouter_json", hook_provider)

    async def enqueue(_: str) -> None:
        job = saved["job"]
        if not job.hook_text_enabled:
            app_module.manager._generate_hook_text(job, saved.get("private") or {}, [])

    monkeypatch.setattr(app_module.manager, "enqueue", enqueue)
    base = {"url": "https://www.youtube.com/watch?v=fixture", "processing_mode": "smart", "count": "2"}
    response = client.post("/api/v1/jobs/clip", data=base)
    assert response.status_code == 202, response.text
    assert response.json()["job"]["hookTextEnabled"] is False
    assert "hook_text" not in [step["id"] for step in response.json()["job"]["steps"]]
    assert provider_calls == 0

    response = client.post("/api/v1/jobs/clip", data={**base, "hook_text": "true", "burn_subtitles": "false"})
    assert response.status_code == 202, response.text
    assert response.json()["job"]["hookTextEnabled"] is True
    assert response.json()["job"]["burnSubtitles"] is False
    assert [step["id"] for step in response.json()["job"]["steps"]].index("hook_text") < [step["id"] for step in response.json()["job"]["steps"]].index("render")
    assert saved["private"]["hook_text"]["enabled"] is True


@pytest.mark.parametrize(("overrides", "reason"), [
    ({"content_format": "long"}, "Long form"),
    ({"batch_mode": "high_volume"}, "High-volume"),
    ({"processing_mode": "fast"}, "Fast mode"),
    ({"source_profile": "music"}, "Music"),
])
def test_hook_text_rejects_ineligible_jobs_with_specific_reason(monkeypatch, overrides, reason) -> None:
    from engine import app as app_module

    monkeypatch.setattr(app_module, "validate_youtube_url", lambda value: value)
    monkeypatch.setattr(app_module.profiles, "smart_available", lambda: True)
    response = client.post("/api/v1/jobs/clip", data={
        "url": "https://www.youtube.com/watch?v=fixture", "hook_text": "true", **overrides,
    })
    assert response.status_code == 422
    assert reason in response.json()["detail"]


def test_hook_text_without_provider_is_queued_for_local_generation(monkeypatch) -> None:
    from engine import app as app_module

    monkeypatch.setattr(app_module, "validate_youtube_url", lambda value: value)
    monkeypatch.setattr(app_module.profiles, "smart_available", lambda: False)
    response = client.post("/api/v1/jobs/clip", data={
        "url": "https://www.youtube.com/watch?v=fixture", "hook_text": "true", "processing_mode": "smart",
    })
    assert response.status_code == 202, response.text
    try:
        payload = response.json()
        assert payload["job"]["hookTextEnabled"] is True
        assert payload["job"]["processingMode"] == "smart"
        assert app_module.db.get_job_private(payload["job"]["id"])["use_openrouter"] is False
    finally:
        app_module.db.delete_project(response.json()["project"]["id"])


@pytest.mark.parametrize(
    "aspect_ratio",
    ["9:16", "16:9", "4:5"],
)
def test_short_smart_speech_api_persists_durable_presentation_choice(monkeypatch, aspect_ratio) -> None:
    from engine import app as app_module

    saved: dict[str, object] = {}
    monkeypatch.setattr(app_module, "validate_youtube_url", lambda value: value)
    monkeypatch.setattr(app_module.profiles, "smart_available", lambda: True)
    monkeypatch.setattr(app_module.db, "save_project", lambda project: saved.update(project=project))
    monkeypatch.setattr(app_module.db, "save_job", lambda job, private=None: saved.update(job=job, private=private))

    async def enqueue(_: str) -> None:
        return None

    monkeypatch.setattr(app_module.manager, "enqueue", enqueue)
    response = client.post("/api/v1/jobs/clip", data={
        "url": "https://www.youtube.com/watch?v=fixture", "processing_mode": "smart",
        "content_format": "short", "aspect_ratio": aspect_ratio, "batch_mode": "standard",
        "count": "2", "burn_subtitles": "false",
    })
    assert response.status_code == 202, response.text
    assert saved["private"]["presentation"] == {"version": 2, "caption": "smart_speech_v2"}
    assert saved["private"]["reaction_policy"] is None
    assert saved["private"]["burn_subtitles"] is False
    assert response.json()["job"]["burnSubtitles"] is False


@pytest.mark.parametrize("fields", [
    {"processing_mode": "fast", "content_format": "short"},
    {"processing_mode": "smart", "content_format": "long"},
    {"processing_mode": "smart", "content_format": "short", "source_profile": "music"},
])
def test_ineligible_jobs_persist_legacy_presentation(monkeypatch, fields) -> None:
    from engine import app as app_module

    saved: dict[str, object] = {}
    monkeypatch.setattr(app_module, "validate_youtube_url", lambda value: value)
    monkeypatch.setattr(app_module.profiles, "smart_available", lambda: True)
    monkeypatch.setattr(app_module.db, "save_project", lambda project: saved.update(project=project))
    monkeypatch.setattr(app_module.db, "save_job", lambda job, private=None: saved.update(job=job, private=private))

    async def enqueue(_: str) -> None:
        return None

    monkeypatch.setattr(app_module.manager, "enqueue", enqueue)
    response = client.post("/api/v1/jobs/clip", data={
        "url": "https://www.youtube.com/watch?v=fixture", "count": "2", **fields,
    })
    assert response.status_code == 202, response.text
    assert saved["private"]["presentation"] == {"version": 1, "caption": "legacy"}
    expected_policy = None if fields.get("source_profile") == "music" else {"version": 1, "name": "ironic_v1"}
    assert saved["private"]["reaction_policy"] == expected_policy


@pytest.mark.parametrize("fields", [
    {"processing_mode": "smart", "content_format": "short", "batch_mode": "standard"},
    {"processing_mode": "smart", "content_format": "long", "batch_mode": "standard"},
    {"processing_mode": "fast", "content_format": "short", "batch_mode": "standard"},
    {"processing_mode": "smart", "content_format": "short", "batch_mode": "high_volume"},
])
def test_speech_reaction_policy_snapshot_is_independent_of_presentation_eligibility(monkeypatch, fields) -> None:
    from engine import app as app_module

    saved: dict[str, object] = {}
    monkeypatch.setattr(app_module, "validate_youtube_url", lambda value: value)
    monkeypatch.setattr(app_module.profiles, "smart_available", lambda: True)
    monkeypatch.setattr(app_module.db, "save_project", lambda project: saved.update(project=project))
    monkeypatch.setattr(app_module.db, "save_job", lambda job, private=None: saved.update(job=job, private=private))

    async def enqueue(_: str) -> None:
        return None

    monkeypatch.setattr(app_module.manager, "enqueue", enqueue)
    response = client.post("/api/v1/jobs/clip", data={
        "url": "https://www.youtube.com/watch?v=fixture", "count": "2", "burn_subtitles": "true", **fields,
    })
    assert response.status_code == 202, response.text
    assert saved["private"]["reaction_policy"] == {"version": 1, "name": "ironic_v1"}


def test_high_volume_clip_api_persists_requested_count_separately(monkeypatch) -> None:
    from engine import app as app_module

    saved: dict[str, object] = {}
    monkeypatch.setattr(app_module, "validate_youtube_url", lambda value: value)
    monkeypatch.setattr(app_module.profiles, "smart_available", lambda: True)
    monkeypatch.setattr(app_module.db, "save_project", lambda project: saved.update(project=project))
    monkeypatch.setattr(app_module.db, "save_job", lambda job, private=None: saved.update(job=job, private=private))

    async def enqueue(_: str) -> None:
        return None

    monkeypatch.setattr(app_module.manager, "enqueue", enqueue)
    response = client.post("/api/v1/jobs/clip", data={
        "url": "https://www.youtube.com/watch?v=fixture", "batch_mode": "high_volume", "count": "500",
        "processing_mode": "smart",
    })
    assert response.status_code == 202, response.text
    body = response.json()
    assert body["project"]["requestedCount"] == 500
    assert body["project"]["batchMode"] == "high_volume"
    assert body["project"]["effectiveTarget"] is None
    assert body["job"]["requestedCount"] == 500
    assert body["job"]["batchMode"] == "high_volume"
    assert body["job"]["processingMode"] == "smart"
    assert body["job"]["plannedCount"] == body["job"]["successfulCount"] == 0
    assert saved["private"]["count"] == 500
    assert saved["private"]["batch_mode"] == "high_volume"
    assert saved["private"]["use_openrouter"] is False


def test_api_persists_a_500_clip_selection() -> None:
    import uuid

    from engine.models import Clip, Job, Project

    project_id, job_id = str(uuid.uuid4()), str(uuid.uuid4())
    project = Project(
        id=project_id, name="500 selection", mode="clip", style="serious", state="complete",
        source_name="YouTube import", source_kind="youtube", requested_count=500,
        batch_mode="high_volume", effective_target=500, latest_job_id=job_id,
    )
    clips = [Clip(
        id=f"clip-{index}", index=index, state="complete", start=index / 10, end=index / 10 + 8,
        duration=8, opening_line=f"Window {index}", library_asset_id=f"asset-{index}", selected=False,
    ) for index in range(1, 501)]
    job = Job(
        id=job_id, project_id=project_id, mode="clip", state="complete", stage="complete",
        stage_label="Complete", progress=100, style="serious", requested_count=500,
        batch_mode="high_volume", effective_target=500, planned_count=500, clips=clips,
    )
    db.save_project(project)
    db.save_job(job, {})

    response = client.put(f"/api/v1/jobs/{job_id}/selection", json={"clipIds": [clip.id for clip in clips]})
    assert response.status_code == 200, response.text
    assert len(response.json()["clips"]) == 500
    assert all(clip["selected"] for clip in response.json()["clips"])
    assert db.get_job(job_id).clips[0].selected is True


def test_high_volume_smart_landscape_uses_transcript_pipeline_and_skips_provider_ordering(monkeypatch) -> None:
    from engine import app as app_module

    saved: dict[str, object] = {}
    monkeypatch.setattr(app_module, "validate_youtube_url", lambda value: value)
    monkeypatch.setattr(app_module.profiles, "smart_available", lambda: True)
    monkeypatch.setattr(app_module.db, "save_project", lambda project: saved.update(project=project))
    monkeypatch.setattr(app_module.db, "save_job", lambda job, private=None: saved.update(job=job, private=private))

    async def enqueue(_: str) -> None:
        return None

    monkeypatch.setattr(app_module.manager, "enqueue", enqueue)
    response = client.post("/api/v1/jobs/clip", data={
        "url": "https://www.youtube.com/watch?v=fixture", "batch_mode": "high_volume", "count": "500",
        "processing_mode": "smart", "content_format": "long",
    })
    assert response.status_code == 202, response.text
    body = response.json()
    assert body["project"]["contentFormat"] == body["job"]["contentFormat"] == "long"
    assert saved["private"]["aspect_ratio"] == "16:9"
    assert body["job"]["processingMode"] == "smart"
    assert [step["id"] for step in body["job"]["steps"]][:6] == [
        "source", "probe", "audio", "transcribe", "openrouter", "local_planning",
    ]
    assert saved["private"]["use_openrouter"] is False


def test_high_volume_music_request_is_rejected_without_changing_music_planning(monkeypatch) -> None:
    from engine import app as app_module

    monkeypatch.setattr(app_module, "validate_youtube_url", lambda value: value)
    response = client.post("/api/v1/jobs/clip", data={
        "url": "https://www.youtube.com/watch?v=fixture", "batch_mode": "high_volume", "source_profile": "music",
    })
    assert response.status_code == 422
    assert "Music keeps its existing non-overlapping planner" in response.json()["detail"]


def test_music_clip_request_forces_smart_and_persists_source_profile(monkeypatch) -> None:
    from engine import app as app_module

    saved: dict[str, object] = {}
    monkeypatch.setattr(app_module, "validate_youtube_url", lambda value: value)
    monkeypatch.setattr(app_module.profiles, "smart_available", lambda: False)
    monkeypatch.setattr(app_module.db, "save_project", lambda project: saved.update(project=project))
    monkeypatch.setattr(app_module.db, "save_job", lambda job, private=None: saved.update(job=job, private=private))

    async def enqueue(_: str) -> None:
        return None

    monkeypatch.setattr(app_module.manager, "enqueue", enqueue)
    folder = app_module.db.list_folders()[0]
    response = client.post("/api/v1/jobs/clip", data={
        "url": "https://www.youtube.com/watch?v=fixture", "source_profile": "music",
        "processing_mode": "fast", "count": "1", "min_duration": "8", "max_duration": "20",
        "library_folder_id": folder.id,
        "subscribe_animation": '{"enabled":true,"version":1,"shortFormLeadSeconds":10}',
    })
    assert response.status_code == 202
    body = response.json()
    assert body["project"]["sourceProfile"] == "music"
    assert body["job"]["sourceProfile"] == "music"
    assert saved["job"].source_profile == "music"
    assert saved["private"]["presentation"] == {"version": 1, "caption": "legacy"}
    assert body["job"]["processingMode"] == "smart"
    assert saved["private"]["use_openrouter"] is False
    assert saved["private"]["subscribe_animation"] == {"version": 1, "enabled": True, "short_form_lead_seconds": 10}


def test_shorts_editor_caption_request_uses_smart_pipeline(monkeypatch) -> None:
    from engine import app as app_module

    saved: dict[str, object] = {}
    monkeypatch.setattr(app_module, "validate_video_upload", lambda *args, **kwargs: {
        "duration": 20.0, "width": 1920, "height": 1080, "audio": True,
    })
    monkeypatch.setattr(app_module.db, "save_project", lambda project: saved.update(project=project))
    monkeypatch.setattr(app_module.db, "save_job", lambda job, private=None: saved.update(job=job, private=private))

    async def enqueue(_: str) -> None:
        return None

    monkeypatch.setattr(app_module.manager, "enqueue", enqueue)
    folder = app_module.db.list_folders()[0]
    response = client.post("/api/v1/jobs/shorts/source", data={
        "start": "2", "end": "8", "aspect_ratio": "4:5", "library_folder_id": folder.id,
        "burn_subtitles": "true",
        "subscribe_animation": '{"enabled":true,"version":1,"shortFormLeadSeconds":10}',
    }, files={"file": ("source.mp4", b"fixture", "video/mp4")})
    assert response.status_code == 202
    body = response.json()
    assert body["job"]["processingMode"] == "smart"
    assert body["job"]["libraryOverlaysEnabled"] is False
    assert [step["id"] for step in body["job"]["steps"]][:4] == ["source", "probe", "audio", "transcribe"]
    assert saved["private"]["processing_mode"] == "smart"
    assert saved["private"]["transcription_language"] == "en"
    assert saved["private"]["subscribe_animation"] == {"version": 1, "enabled": True, "short_form_lead_seconds": 10}


def test_shorts_library_request_persists_animation_configuration(monkeypatch, tmp_path: Path) -> None:
    from engine import app as app_module
    from engine.models import Asset

    saved: dict[str, object] = {}
    source = tmp_path / "library-source.mp4"
    asset = Asset(id="animation-source", title="Source", filename="source.mp4", media_type="video/mp4", content_hash="a" * 64)
    monkeypatch.setattr(app_module.db, "get_asset", lambda asset_id: asset if asset_id == asset.id else None)
    monkeypatch.setattr(app_module.db, "blob_relative_path", lambda _: "blobs/sha256/aa/source.mp4")
    monkeypatch.setattr(app_module, "confined", lambda *_: source)
    monkeypatch.setattr(app_module, "probe", lambda *_: {"duration": 20.0, "width": 1920, "height": 1080, "audio": True})
    monkeypatch.setattr(app_module.db, "save_project", lambda project: saved.update(project=project))
    monkeypatch.setattr(app_module.db, "save_job", lambda job, private=None: saved.update(job=job, private=private))

    async def enqueue(_: str) -> None:
        return None

    monkeypatch.setattr(app_module.manager, "enqueue", enqueue)
    folder = app_module.db.list_folders()[0]
    response = client.post("/api/v1/jobs/shorts", json={
        "assetId": asset.id, "start": 2, "end": 12, "aspectRatio": "1:1", "libraryFolderId": folder.id,
        "subscribeAnimation": {"enabled": True, "version": 1, "shortFormLeadSeconds": 5},
    })
    assert response.status_code == 202, response.text
    assert saved["private"]["trim_start"] == 2
    assert saved["private"]["trim_end"] == 12
    assert saved["private"]["source_path"] == str(source)
    assert saved["private"]["source_hash"] == asset.content_hash
    assert saved["private"]["transcription_language"] == "en"
    assert response.json()["project"]["sourceName"] == asset.filename
    assert response.json()["job"]["clips"][0]["start"] == 2
    assert response.json()["job"]["clips"][0]["end"] == 12
    assert response.json()["job"]["clips"][0]["duration"] == 10
    assert saved["private"]["subscribe_animation"] == {"version": 1, "enabled": True, "short_form_lead_seconds": 5}


def test_shorts_json_rejects_boolean_trim_values() -> None:
    response = client.post("/api/v1/jobs/shorts", json={"assetId": "unused", "start": True})
    assert response.status_code == 422


def test_music_upload_accepts_requested_count_beyond_source_capacity(monkeypatch, tmp_path: Path) -> None:
    from engine import app as app_module

    saved: dict[str, object] = {}
    monkeypatch.setattr(app_module, "settings", replace(app_module.settings, data_path=tmp_path))

    async def stream_upload(upload, destination: Path, _max_bytes: int) -> tuple[int, str]:
        destination.parent.mkdir(parents=True, exist_ok=True)
        payload = await upload.read()
        destination.write_bytes(payload)
        return len(payload), "a" * 64

    monkeypatch.setattr(app_module, "_stream_upload", stream_upload)
    monkeypatch.setattr(app_module, "validate_video_upload", lambda *args, **kwargs: {
        "duration": 256.9, "width": 1920, "height": 1080, "audio": True,
    })
    monkeypatch.setattr(app_module.db, "save_project", lambda project: saved.update(project=project))
    monkeypatch.setattr(app_module.db, "save_job", lambda job, private=None: saved.update(job=job, private=private))

    async def enqueue(_: str) -> None:
        return None

    monkeypatch.setattr(app_module.manager, "enqueue", enqueue)
    folder = app_module.db.list_folders()[0]
    response = client.post("/api/v1/jobs/clip", data={
        "source_profile": "music", "count": "13", "min_duration": "20", "max_duration": "60",
        "library_folder_id": folder.id,
    }, files={"file": ("song.mp4", b"fixture", "video/mp4")})
    assert response.status_code == 202, response.text
    assert response.json()["job"]["requestedCount"] == 13
    assert saved["private"]["count"] == 13
    assert saved["private"]["min_duration"] == 20
    assert saved["private"]["source_metadata"]["duration"] == 256.9


def test_clip_api_rejects_non_finite_source_duration_before_queueing(monkeypatch, tmp_path: Path) -> None:
    from engine import app as app_module

    saved: dict[str, object] = {}
    monkeypatch.setattr(app_module, "settings", replace(app_module.settings, data_path=tmp_path))
    monkeypatch.setattr(app_module, "validate_video_upload", lambda *args, **kwargs: {
        "duration": float("nan"), "width": 320, "height": 180, "audio": True,
    })
    monkeypatch.setattr(app_module.db, "save_project", lambda project: saved.update(project=project))
    monkeypatch.setattr(app_module.db, "save_job", lambda job, private=None: saved.update(job=job, private=private))

    async def enqueue(_: str) -> None:
        raise AssertionError("enqueue must not run when batch duration is invalid")

    async def stream_upload(upload, destination: Path, _max_bytes: int) -> tuple[int, str]:
        destination.parent.mkdir(parents=True, exist_ok=True)
        payload = await upload.read()
        destination.write_bytes(payload)
        return len(payload), "b" * 64

    monkeypatch.setattr(app_module, "_stream_upload", stream_upload)
    monkeypatch.setattr(app_module.manager, "enqueue", enqueue)
    source_dir = tmp_path / "jobs"
    response = client.post("/api/v1/jobs/clip", files={"file": ("clip.mp4", b"fixture", "video/mp4")}, data={"count": "2"})
    assert response.status_code == 422, response.text
    assert "duration" in response.json()["detail"].casefold()
    assert "project" not in saved
    assert "job" not in saved
    assert list(source_dir.rglob("source.*")) == []


def test_clip_api_rejects_non_finite_source_duration_before_staging_music_track(monkeypatch, tmp_path: Path) -> None:
    from engine import app as app_module

    saved: dict[str, object] = {}
    streamed: list[str] = []
    monkeypatch.setattr(app_module, "settings", replace(app_module.settings, data_path=tmp_path))
    monkeypatch.setattr(app_module, "validate_video_upload", lambda *args, **kwargs: {
        "duration": float("nan"), "width": 320, "height": 180, "audio": True,
    })
    monkeypatch.setattr(app_module.db, "save_project", lambda project: saved.update(project=project))
    monkeypatch.setattr(app_module.db, "save_job", lambda job, private=None: saved.update(job=job, private=private))

    def fail_validate_audio(*_args, **_kwargs):
        raise AssertionError("validate_audio_track must not run when batch duration is invalid")

    def fail_register_file(*_args, **_kwargs):
        raise AssertionError("rules.register_file must not run when batch duration is invalid")

    async def enqueue(_: str) -> None:
        raise AssertionError("enqueue must not run when batch duration is invalid")

    async def stream_upload(upload, destination: Path, _max_bytes: int) -> tuple[int, str]:
        streamed.append(destination.name)
        destination.parent.mkdir(parents=True, exist_ok=True)
        payload = await upload.read()
        destination.write_bytes(payload)
        return len(payload), "c" * 64

    monkeypatch.setattr(app_module, "_stream_upload", stream_upload)
    monkeypatch.setattr(app_module, "validate_audio_track", fail_validate_audio)
    monkeypatch.setattr(app_module.rules, "register_file", fail_register_file)
    monkeypatch.setattr(app_module.manager, "enqueue", enqueue)

    source_dir = tmp_path / "jobs"
    response = client.post(
        "/api/v1/jobs/clip",
        files=[
            ("file", ("clip.mp4", b"fixture", "video/mp4")),
            ("music_track_file", ("song.mp3", b"mp3fixture", "audio/mpeg")),
        ],
        data={"source_profile": "music", "count": "2"},
    )
    assert response.status_code == 422, response.text
    assert "duration" in response.json()["detail"].casefold()
    assert streamed == ["source.mp4"]
    assert "project" not in saved
    assert "job" not in saved
    assert [path for path in source_dir.rglob("*") if path.is_file()] == []


def test_project_name_normalization_has_safe_fallbacks() -> None:
    assert _project_name("  QA Browser Test  ", "Fallback") == "QA Browser Test"
    assert _project_name("\t\n", "Generated source") == "Generated source"
    assert len(_project_name("x" * 200, "Fallback")) == 160


def test_health_is_honest_and_hides_host_path() -> None:
    response = client.get("/api/v1/health")
    assert response.status_code == 200
    body = response.json()
    assert body["status"] in {"ready", "degraded", "starting"}
    assert body["dataPath"] in {"Container data directory", "Local mounted data directory"}
    assert "/app/" not in body["dataPath"]
    assert "planning" in body["fallbacks"]


def test_health_aliases_stay_available_when_mounted_data_does_not_support_statvfs(monkeypatch) -> None:
    def unsupported_disk_usage(_: Path) -> object:
        raise OSError(95, "Operation not supported")

    monkeypatch.setattr("engine.app.shutil.disk_usage", unsupported_disk_usage)

    client_without_disk_usage = TestClient(app, raise_server_exceptions=False)
    for path in ("/api/health", "/api/v1/health"):
        response = client_without_disk_usage.get(path)
        assert response.status_code == 200
        assert response.json()["freeBytes"] == 0


def test_storage_diagnostics_stay_available_without_statvfs(monkeypatch, tmp_path: Path) -> None:
    (tmp_path / "jobs").mkdir()
    (tmp_path / "jobs" / "retained.json").write_text("{}")
    configured_settings = replace(settings, data_path=tmp_path, retention_days=17, max_retained_jobs=23)
    monkeypatch.setattr("engine.app.settings", configured_settings)

    def unsupported_disk_usage(_: Path) -> None:
        raise OSError(95, "Operation not supported")

    monkeypatch.setattr("engine.app.shutil.disk_usage", unsupported_disk_usage)

    response = client.get("/api/v1/storage")

    assert response.status_code == 200, response.text
    body = response.json()
    assert body["freeBytes"] == 0
    assert body["totalBytes"] == 0
    assert body["files"] == {"jobs": 1, "blobs": 0, "library": 0, "cache": 0, "exports": 0}
    assert body["retentionDays"] == configured_settings.retention_days
    assert body["maxRetainedJobs"] == configured_settings.max_retained_jobs


def test_provider_secrets_are_masked_and_never_returned() -> None:
    key = "sk-or-v1-a-very-private-test-key"
    response = client.post("/api/v1/profiles", json={
        "name": "Only OpenRouter", "textModelId": "openai/test", "openrouterKey": key,
        "persistence": "encrypted", "selected": True,
    })
    assert response.status_code == 200, response.text
    serialized = response.text
    assert key not in serialized
    assert response.json()["openrouterMasked"].endswith("-key")
    listed = client.get("/api/v1/profiles").text
    assert key not in listed


def test_provider_test_validates_text_and_never_returns_secret(monkeypatch) -> None:
    created = client.post("/api/v1/profiles", json={
        "name": "Text provider verification", "textModelId": "openai/test",
        "openrouterKey": "openrouter-secret", "persistence": "encrypted", "selected": True,
    }).json()

    class Response:
        def __init__(self, status_code: int, payload: dict[str, object]):
            self.status_code = status_code
            self._payload = payload

        def json(self):
            return self._payload

    class Client:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *_: object):
            return None

        async def get(self, url: str, **_: object):
            return Response(401, {})

        async def post(self, url: str, **_: object):
            return Response(200, {"choices": [{"message": {"content": '{"ok":true}'}}]})

    monkeypatch.setattr("engine.providers.httpx.AsyncClient", lambda **_: Client())
    response = client.post(f"/api/v1/profiles/{created['id']}/test")
    assert response.status_code == 200
    assert response.json()["textStatus"] == "invalid_credentials"
    assert "openrouter-secret" not in response.text


def test_openrouter_test_requires_a_structured_generation(monkeypatch) -> None:
    created = client.post("/api/v1/profiles", json={
        "name": "Generation verification", "textModelId": "openai/test", "openrouterKey": "verification-secret",
        "persistence": "encrypted", "selected": True,
    }).json()

    class Response:
        status_code = 200

        def __init__(self, payload: dict[str, object]):
            self.payload = payload

        def json(self):
            return self.payload

    class Client:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *_: object):
            return None

        async def get(self, *_: object, **__: object):
            return Response({"data": [{"id": "openai/test"}]})

        async def post(self, *_: object, **__: object):
            return Response({"choices": [{"message": {"content": '{"ok":true}'}}]})

    monkeypatch.setattr("engine.providers.httpx.AsyncClient", lambda **_: Client())
    response = client.post(f"/api/v1/profiles/{created['id']}/test")
    assert response.status_code == 200
    assert response.json()["textStatus"] == "connected"
    assert "text generation succeeded" in response.json()["textMessage"]


def test_invalid_profile_input_never_echoes_a_raw_key() -> None:
    raw_key = "sensitive-" + "x" * 600
    response = client.post("/api/v1/profiles", json={"name": "Too long", "openrouterKey": raw_key})
    assert response.status_code == 422
    assert raw_key not in response.text


def test_library_dedup_and_match_explanation() -> None:
    upload = {"file": ("poster.png", b"small-fixture-image-bytes", "image/png")}
    data = {"title": "Beatles poster", "tags": "music, band", "triggers": "The Beatles", "policy": "prefer", "licence": "User supplied"}
    first = client.post("/api/v1/library/assets", files=upload, data=data)
    second = client.post("/api/v1/library/assets", files=upload, data=data)
    assert first.status_code == second.status_code == 200
    assert first.json()["id"] == second.json()["id"]
    assert "previewUrl" in first.json()
    assert "AppData" not in first.json()["previewUrl"] and "\\" not in first.json()["previewUrl"]
    preview = client.get(first.json()["previewUrl"])
    assert preview.status_code == 200
    assert preview.content == b"small-fixture-image-bytes"
    assert client.get(first.json()["previewUrl"].replace("signature=", "signature=tampered")).status_code == 403
    match = client.get("/api/v1/library/match", params={"text": "The Beatles changed music"})
    assert match.status_code == 200
    assert match.json()["selected"]["title"] == "Beatles poster"


def test_library_thumbnail_route_enforces_signed_blob_scope_expiry_and_confinement(monkeypatch, tmp_path: Path) -> None:
    from engine import app as app_module
    from engine.models import Asset

    asset = Asset(id="thumbnail-test", title="Thumbnail", filename="source.mp4", media_type="video/mp4", content_hash="a" * 64, blob_id="blob-safe")
    source = tmp_path / "blobs" / "safe.mp4"
    source.parent.mkdir()
    source.write_bytes(b"source bytes")
    thumbnail = tmp_path / "thumbnail.jpg"
    thumbnail.write_bytes(b"\xff\xd8" + b"x" * 1100)
    monkeypatch.setattr(app_module, "settings", replace(settings, data_path=tmp_path))
    monkeypatch.setattr(app_module.db, "get_asset", lambda asset_id: asset if asset_id == asset.id else None)
    monkeypatch.setattr(app_module.db, "blob_relative_path", lambda blob_id: "blobs/safe.mp4" if blob_id == "blob-safe" else "blobs/other.mp4")
    from engine.security import confined as confined_path
    monkeypatch.setattr(app_module, "confined", confined_path)

    async def extracted(*_args, **_kwargs):
        return thumbnail

    monkeypatch.setattr(app_module, "get_thumbnail", extracted)
    expires, signature = signer.sign("library-thumbnail:blob-safe:v1")
    response = client.get(f"/api/v1/library/assets/{asset.id}/thumbnail", params={"expires": expires, "signature": signature})
    assert response.status_code == 200
    assert response.headers["content-type"].startswith("image/jpeg")
    assert response.content == thumbnail.read_bytes()

    assert client.get(f"/api/v1/library/assets/{asset.id}/thumbnail", params={"expires": expires, "signature": signature + "x"}).status_code == 403
    video_expires, video_signature = signer.sign(f"library-asset:{asset.id}:{asset.blob_id}")
    assert client.get(f"/api/v1/library/assets/{asset.id}/thumbnail", params={"expires": video_expires, "signature": video_signature}).status_code == 403
    renewed = client.get(f"/api/v1/library/assets/{asset.id}/thumbnail-url")
    assert renewed.status_code == 200
    fresh_url = renewed.json()["thumbnailUrl"]
    assert fresh_url.startswith(f"/api/v1/library/assets/{asset.id}/thumbnail?")

    async def corrupt_source(*_args, **_kwargs):
        raise RuntimeError("Could not decode a video frame")

    monkeypatch.setattr(app_module, "get_thumbnail", corrupt_source)
    failed = client.get(f"/api/v1/library/assets/{asset.id}/thumbnail", params={"expires": expires, "signature": signature})
    assert failed.status_code == 503
    assert failed.json()["detail"] == "Thumbnail is temporarily unavailable"
    other_expires, other_signature = signer.sign("library-thumbnail:blob-other:v1")
    assert client.get(f"/api/v1/library/assets/{asset.id}/thumbnail", params={"expires": other_expires, "signature": other_signature}).status_code == 403
    assert client.get(f"/api/v1/library/assets/{asset.id}/thumbnail", params={"expires": 1, "signature": signature}).status_code == 403

    monkeypatch.setattr(app_module.db, "blob_relative_path", lambda _: "../../outside.mp4")
    invalid_path = client.get(f"/api/v1/library/assets/{asset.id}/thumbnail", params={"expires": expires, "signature": signature})
    assert invalid_path.status_code == 400
    assert invalid_path.json()["detail"] == "Invalid media reference"


def test_orphaned_thumbnail_cache_is_pruned_against_live_video_assets(monkeypatch, tmp_path: Path) -> None:
    from engine import app as app_module, thumbnails

    monkeypatch.setattr(app_module, "settings", replace(settings, data_path=tmp_path))
    live_blob_id = "a" * 64
    monkeypatch.setattr(
        app_module.db,
        "list_assets",
        lambda **_kwargs: [SimpleNamespace(blob_id=live_blob_id, media_type="video/mp4")],
    )
    retained = tmp_path / thumbnails.thumbnail_relative(live_blob_id)
    orphaned = tmp_path / thumbnails.thumbnail_relative("b" * 64)
    retained.parent.mkdir(parents=True)
    orphaned.parent.mkdir(parents=True)
    retained.write_bytes(b"retained")
    orphaned.write_bytes(b"orphaned")

    app_module._prune_orphaned_thumbnails()

    assert retained.is_file()
    assert not orphaned.exists()


def test_zip_download_uses_unicode_archive_filename(monkeypatch, tmp_path: Path) -> None:
    relative = "exports/job/Café - Launch.zip"
    target = tmp_path / relative
    target.parent.mkdir(parents=True)
    target.write_bytes(b"zip bytes")
    monkeypatch.setattr("engine.app.settings", replace(settings, data_path=tmp_path))
    expires, signature = signer.sign(relative)
    response = client.get(f"/api/v1/files/{relative}", params={"expires": expires, "signature": signature})
    assert response.status_code == 200
    assert "filename*=utf-8''Caf%C3%A9%20-%20Launch.zip" in response.headers["content-disposition"]


def test_download_traversal_and_bad_signature_fail_safely() -> None:
    response = client.get("/api/v1/files/jobs/../../secrets/instance.key", params={"expires": 9999999999, "signature": "wrong"})
    assert response.status_code in {403, 404}


def test_invalid_url_import_does_not_create_a_project() -> None:
    response = client.post("/api/v1/jobs/clip", data={"url": "http://127.0.0.1/internal", "style": "hype", "count": 2, "min_duration": 10, "max_duration": 30, "aspect_ratio": "9:16"})
    assert response.status_code == 422


def test_long_form_always_resolves_to_the_fast_pipeline() -> None:
    """Long form renders through the fast pipeline whatever mode was asked for,
    so every caller that builds a checklist must agree on that. When the creation
    route decided on processing mode alone, a long-form Auto/Smart job was given
    the smart checklist and then died in the fast renderer on a missing 'plan'
    step. engine/app.py builds the creation checklist from this predicate."""
    from engine.jobs import uses_fast_pipeline

    assert uses_fast_pipeline("smart", "long") is True
    assert uses_fast_pipeline("fast", "long") is True
    assert uses_fast_pipeline("fast", "short") is True
    assert uses_fast_pipeline("smart", "short") is False
    assert uses_fast_pipeline(None, None) is False


@pytest.mark.parametrize(
    ("filename", "content_type"),
    [
        ("vector.svg", "image/svg+xml"),
        ("vector.svg", "image/svg+xml; charset=utf-8"),
        ("vector.svg", "image/png"),
        ("vector.svgz", "image/png"),
        ("diagram.png", "image/svg+xml"),
    ],
)
def test_library_upload_rejects_svg_media_types(filename: str, content_type: str) -> None:
    upload = {"file": (filename, b'<svg xmlns="http://www.w3.org/2000/svg"></svg>', content_type)}
    response = client.post("/api/v1/library/assets", files=upload, data={"title": "Vector graphic"})
    assert response.status_code == 415


def test_library_preview_sets_nosniff_and_forces_attachment_for_svg(monkeypatch, tmp_path: Path) -> None:
    from engine import app as app_module
    from engine.models import Asset

    png_upload = {"file": ("card.png", b"small-png-bytes", "image/png")}
    created = client.post("/api/v1/library/assets", files=png_upload, data={"title": "Card"})
    assert created.status_code == 200
    preview = client.get(created.json()["previewUrl"])
    assert preview.status_code == 200
    assert preview.headers.get("x-content-type-options") == "nosniff"
    assert preview.headers["content-type"].startswith("image/png")

    svg_blob = tmp_path / "blobs" / "legacy.svg"
    svg_blob.parent.mkdir(parents=True)
    svg_blob.write_bytes(b'<svg xmlns="http://www.w3.org/2000/svg"></svg>')
    asset = Asset(
        id="legacy-svg-asset",
        title="Legacy vector",
        filename="legacy.svg",
        media_type="image/svg+xml",
        content_hash="c" * 64,
        blob_id="blob-legacy-svg",
    )
    monkeypatch.setattr(app_module, "settings", replace(settings, data_path=tmp_path))
    monkeypatch.setattr(app_module.db, "get_asset", lambda asset_id: asset if asset_id == asset.id else None)
    monkeypatch.setattr(app_module.db, "blob_relative_path", lambda blob_id: "blobs/legacy.svg" if blob_id == asset.blob_id else None)

    expires, signature = signer.sign(f"library-asset:{asset.id}:{asset.blob_id}")
    legacy_preview = client.get(
        f"/api/v1/library/assets/{asset.id}/preview",
        params={"expires": expires, "signature": signature},
    )
    assert legacy_preview.status_code == 200
    assert legacy_preview.headers["content-type"] == "application/octet-stream"
    assert "attachment" in legacy_preview.headers.get("content-disposition", "")
    assert legacy_preview.headers.get("x-content-type-options") == "nosniff"
    assert "sandbox" in legacy_preview.headers.get("content-security-policy", "")


@pytest.mark.parametrize(
    ("filename", "content_type"),
    [
        ("playlist.m3u8", "image/png"),
        ("manifest.mpd", "image/jpeg"),
        ("list.ffconcat", "image/webp"),
        ("notes.txt", "image/png"),
        ("clip.m3u8", "audio/mpeg"),
        ("image.mp4", "image/png"),
        ("audio.png", "audio/mpeg"),
    ],
)
def test_library_upload_rejects_unsupported_file_extensions(filename: str, content_type: str) -> None:
    upload = {"file": (filename, b"placeholder-media-bytes", content_type)}
    response = client.post("/api/v1/library/assets", files=upload, data={"title": "Unsupported extension"})
    assert response.status_code == 415


def test_overlay_inputs_reject_unsupported_extension(tmp_path: Path) -> None:
    from engine.media import MediaError, _overlay_inputs

    command: list[str] = ["ffmpeg"]
    with pytest.raises(MediaError, match="Unsupported overlay"):
        _overlay_inputs(command, [(tmp_path / "playlist.m3u8", 0.0, 2.0)])


def _creation_request(host: str) -> SimpleNamespace:
    return SimpleNamespace(client=SimpleNamespace(host=host))


def test_creation_rate_limit_forgets_idle_clients_but_keeps_active_ones(monkeypatch: pytest.MonkeyPatch) -> None:
    """Many distinct clients that stopped creating projects must not be tracked forever."""
    from collections import deque
    from engine import app as app_module

    now = 10_000.0
    monkeypatch.setattr(app_module, "_next_creation_sweep", 0.0)
    monkeypatch.setattr(app_module.time, "monotonic", lambda: now)
    for index in range(1_100):
        app_module.creation_times[f"idle-{index}"] = deque([now - 120.0])
    app_module.creation_times["recent"] = deque([now - 61.0, now - 5.0])
    app_module.creation_times["at-limit"] = deque([now - 30.0] * 10)

    app_module._rate_limit(_creation_request("new-client"))

    assert set(app_module.creation_times) == {"recent", "at-limit", "new-client"}
    assert app_module.creation_times["recent"][-1] == now - 5.0
    with pytest.raises(HTTPException) as blocked:
        app_module._rate_limit(_creation_request("at-limit"))
    assert blocked.value.status_code == 429


def test_creation_rate_limit_scans_for_idle_clients_at_most_once_a_minute(monkeypatch: pytest.MonkeyPatch) -> None:
    """The scan blocks the event loop, so it must not run on every creation request."""
    from collections import deque
    from engine import app as app_module

    clock = [10_000.0]
    monkeypatch.setattr(app_module, "_next_creation_sweep", 0.0)
    monkeypatch.setattr(app_module.time, "monotonic", lambda: clock[0])
    app_module._rate_limit(_creation_request("first"))
    idle = {f"idle-{index}" for index in range(1_100)}
    for key in idle:
        app_module.creation_times[key] = deque([clock[0] - 120.0])

    clock[0] += 59.0
    app_module._rate_limit(_creation_request("second"))
    assert idle <= set(app_module.creation_times)

    clock[0] += 1.5
    app_module._rate_limit(_creation_request("third"))
    assert set(app_module.creation_times) == {"second", "third"}


