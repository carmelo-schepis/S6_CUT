from __future__ import annotations

import math
from datetime import date

import pytest

from engine.database import Database, UNSORTED_FOLDER_ID
from engine.library import LibraryRules, visual_concept
from engine.models import Asset, Clip, Job, Project


def asset(
    asset_id: str, title: str, policy: str, triggers: list[str], *,
    tags: list[str] | None = None, negative: list[str] | None = None, active_from: str | None = None,
    active_until: str | None = None,
) -> Asset:
    return Asset(
        id=asset_id, title=title, media_type="image/png", filename="asset.png", tags=tags or [], triggers=triggers,
        negative_triggers=negative or [], policy=policy, active_from=active_from, active_until=active_until,
        licence="User supplied", content_hash=asset_id * 8,
    )


@pytest.mark.parametrize("query", [r"raw\cut", '"demo"', "tail\\", "100%_raw", "café", "🎬"])
def test_asset_page_search_matches_literal_text(tmp_path, query):
    db = Database(tmp_path / "db.sqlite3")
    db.save_asset(asset("match", 'Launch 100%_raw\\cut "demo" café 🎬 tail\\', "neutral", []))
    db.save_asset(asset("other", "Launch 100xxraw/cut demo cafe", "neutral", []))

    items, has_more = db.list_assets_page(search=query, page_size=1)

    assert [item.id for item in items] == ["match"]
    assert has_more is False


@pytest.mark.parametrize(
    ("query", "should_match"),
    [
        ("my son graduated today", True),
        ("person interview on the news", False),
        ("reasons to watch this", False),
    ],
)
def test_single_token_titles_match_whole_words_not_substrings(tmp_path, query: str, should_match: bool) -> None:
    db = Database(tmp_path / "db.sqlite3")
    db.save_asset(asset("son-logo", "son", "prefer", []))
    result = LibraryRules(db, tmp_path / "library").explain(query)
    if should_match:
        assert result.selected and result.selected.id == "son-logo"
    else:
        assert result.selected is None


def test_multi_word_titles_still_match_as_phrases(tmp_path) -> None:
    db = Database(tmp_path / "db.sqlite3")
    db.save_asset(asset("beatles-art", "The Beatles", "prefer", []))
    rules = LibraryRules(db, tmp_path / "library")
    assert rules.explain("The Beatles changed popular music").selected.id == "beatles-art"
    assert rules.explain("beatlesmania tour").selected is None


def test_multi_word_tags_match_as_phrases_without_matching_unrelated_single_tokens(tmp_path) -> None:
    db = Database(tmp_path / "db.sqlite3")
    db.save_asset(asset("poster", "Beatles poster", "prefer", [], tags=["The Beatles"]))
    db.save_asset(asset("noise", "Art department", "prefer", [], tags=["art"]))
    rules = LibraryRules(db, tmp_path / "library")

    result = rules.explain("The Beatles changed popular music")

    assert result.selected and result.selected.id == "poster"
    assert "The Beatles" in result.matched_triggers
    assert result.score == 12 + 18

    partial = rules.explain("The Beatlesmania tour")
    assert partial.selected is None

    no_art = rules.explain("This smart campaign keeps going")
    assert no_art.selected is None or no_art.selected.id != "noise"


def test_required_prefer_never_and_negative_rules_are_explainable(tmp_path) -> None:
    db = Database(tmp_path / "db.sqlite3")
    db.save_asset(asset("a", "Beatles poster", "prefer", ["The Beatles"]))
    db.save_asset(asset("b", "Blocked image", "never", ["Beatles"]))
    db.save_asset(asset("c", "Required campaign", "required", ["campaign"], negative=["competitor"]))
    rules = LibraryRules(db, tmp_path / "library")

    result = rules.explain("The Beatles changed popular music")
    assert result.selected and result.selected.id == "a"
    assert "The Beatles" in result.matched_triggers
    assert any(item["assetId"] == "b" and "Never" in item["reason"] for item in result.rejected)

    blocked = rules.explain("Our campaign compares a competitor")
    assert blocked.selected is None
    assert any(item["assetId"] == "c" and "Negative" in item["reason"] for item in blocked.rejected)


def test_expired_required_asset_is_excluded_before_ranking(tmp_path) -> None:
    db = Database(tmp_path / "db.sqlite3")
    db.save_asset(asset("d", "Old campaign", "required", ["launch"], active_until="2024-01-01"))
    result = LibraryRules(db, tmp_path / "library").explain("launch", on_date=date(2026, 8, 13))
    assert result.selected is None
    assert result.rejected[0]["reason"] == "Active date range has ended"


@pytest.mark.parametrize("bound", ["active_from", "active_until"])
def test_corrupt_active_dates_reject_one_asset_without_breaking_matching(tmp_path, bound: str) -> None:
    db = Database(tmp_path / "db.sqlite3")
    db.save_asset(asset("corrupt", "Bad dates", "prefer", ["launch"], **{bound: "not-a-date"}))
    db.save_asset(asset("good", "Launch poster", "prefer", ["launch"]))
    rules = LibraryRules(db, tmp_path / "library")

    result = rules.explain("launch event", on_date=date(2026, 8, 13))

    assert result.selected and result.selected.id == "good"
    assert any(item["assetId"] == "corrupt" and item["reason"] == "Active date range is invalid" for item in result.rejected)


@pytest.mark.parametrize("media_type", ["audio/mpeg", "audio/mp4", "audio/wav"])
def test_soundtrack_cannot_match_as_a_visual_even_when_required(tmp_path, media_type):
    db = Database(tmp_path / "db.sqlite3")
    song = asset("song", "song", "required", ["song"])
    song.media_type = media_type
    db.save_asset(song)
    rules = LibraryRules(db, tmp_path / "library")
    query = "Follow the selected background song through this whole video"
    explanation = rules.explain(query)
    assert explanation.selected is None
    assert explanation.rejected == [{"assetId": song.id, "title": song.title, "reason": "This asset has no visual media for an overlay"}]
    assert rules.resolve(query).asset is None
    picture = asset("picture", "Song picture", "neutral", ["song"])
    db.save_asset(picture)
    assert rules.explain(query).selected.id == picture.id


def test_managed_video_registration_is_idempotent_and_independently_durable(tmp_path) -> None:
    db = Database(tmp_path / "db.sqlite3")
    rules = LibraryRules(db, tmp_path / "library")
    source = tmp_path / "jobs" / "job-1" / "clips" / "cut.mp4"
    source.parent.mkdir(parents=True)
    source.write_bytes(b"validated-video")
    metadata = {"duration": 12.5, "width": 1080, "height": 1920}

    first = rules.register_managed_video(
        source, title="Campaign — Cut 01", origin="generated-clip",
        project_id="project-1", job_id="job-1", clip_id="clip-1", metadata=metadata,
    )
    second = rules.register_managed_video(
        source, title="Campaign — Cut 01", origin="generated-clip",
        project_id="project-1", job_id="job-1", clip_id="clip-1", metadata=metadata,
    )

    assert first.id == second.id
    assert len(db.list_assets()) == 1
    assert first.origin == "generated-clip"
    assert first.source_clip_id == "clip-1"
    assert first.duration_seconds == 12.5
    relative = db.blob_relative_path(first.blob_id)
    assert relative and relative.startswith("blobs/sha256/")
    managed = tmp_path / relative
    source.unlink()
    assert managed.read_bytes() == b"validated-video"
    assert db.blob_reference_count(first.blob_id) == 2  # asset + clip

    # The same bytes in another project get their own relationship record, not another blob.
    other = rules.register_managed_video(
        managed, title="Other — Cut 01", origin="generated-clip",
        project_id="project-2", job_id="job-2", clip_id="clip-2", metadata=metadata,
    )
    assert other.id != first.id
    assert other.blob_id == first.blob_id
    assert len(db.list_assets()) == 2


def test_registration_rejects_mismatched_content_hash_before_publishing(tmp_path) -> None:
    db = Database(tmp_path / "db.sqlite3")
    rules = LibraryRules(db, tmp_path / "library")
    source = tmp_path / "clip.mp4"
    source.write_bytes(b"actual media")

    with pytest.raises(ValueError, match="Provided content hash does not match"):
        rules.register_file(
            source, title="Clip", media_type="video/mp4", origin="manual-import",
            folder_id=UNSORTED_FOLDER_ID, content_hash="not-the-file-hash",
        )

    assert db.list_assets() == []
    assert not (tmp_path / "blobs").exists()


def test_library_and_project_record_deletion_keep_shared_media_safe(tmp_path) -> None:
    db = Database(tmp_path / "db.sqlite3")
    rules = LibraryRules(db, tmp_path / "library")
    output = tmp_path / "jobs" / "job" / "clips" / "cut.mp4"
    output.parent.mkdir(parents=True)
    output.write_bytes(b"shared-output")
    metadata = {"duration": 8, "width": 1080, "height": 1920}
    asset = rules.register_managed_video(
        output, title="Client — Cut 01", origin="generated-clip",
        project_id="project", job_id="job", clip_id="clip", metadata=metadata,
    )
    project = Project(id="project", name="Client", mode="clip", style="educational", state="complete", source_name="source.mp4", source_kind="upload", requested_count=1, latest_job_id="job")
    clip = Clip(id="clip", index=1, state="complete", start=0, end=8, duration=8, opening_line="Cut", output_name="cut.mp4", blob_id=asset.blob_id)
    job = Job(id="job", project_id="project", mode="clip", state="complete", stage="complete", stage_label="Ready", progress=100, style="educational", clips=[clip])
    db.save_project(project)
    db.save_job(job)
    db.delete_asset(asset.id)
    assert output.read_bytes() == b"shared-output"
    assert db.blob_reference_count(asset.blob_id) == 1

    # Re-register, then delete the project records: the Library reference remains usable.
    asset = rules.register_managed_video(
        output, title="Client — Cut 01", origin="generated-clip",
        project_id="project", job_id="job", clip_id="clip", metadata=metadata,
    )
    db.delete_project("project")
    relative = db.blob_relative_path(asset.blob_id)
    assert relative and (tmp_path / relative).is_file()
    assert db.get_asset(asset.id) is not None


def test_library_registration_drops_non_finite_duration_metadata(tmp_path) -> None:
    """FFprobe should never publish corrupt durations, but manual imports must not persist infinity."""
    db = Database(tmp_path / "db.sqlite3")
    rules = LibraryRules(db, tmp_path / "library")
    source = tmp_path / "clip.mp4"
    source.write_bytes(b"video")
    base = dict(
        title="Clip", origin="generated-clip", project_id="p", job_id="j",
        clip_id="c", folder_id=UNSORTED_FOLDER_ID,
    )

    for bad_duration in (math.inf, -math.inf, math.nan):
        asset = rules.register_managed_video(
            source, metadata={"duration": bad_duration, "width": 1080, "height": 1920}, **base,
        )
        assert asset.duration_seconds is None, f"expected None for {bad_duration!r}, got {asset.duration_seconds!r}"


@pytest.mark.parametrize(
    ("field", "bad_value"),
    [
        ("width", math.nan),
        ("width", math.inf),
        ("width", -1080),
        ("width", 1920.5),
        ("height", math.nan),
        ("height", 0),
        ("height", True),
    ],
)
def test_library_registration_drops_non_finite_dimension_metadata(tmp_path, field: str, bad_value: object) -> None:
    """Corrupt probe dimensions must not abort Library registration."""
    db = Database(tmp_path / "db.sqlite3")
    rules = LibraryRules(db, tmp_path / "library")
    source = tmp_path / "clip.mp4"
    source.write_bytes(b"video")
    metadata = {"duration": 12, "width": 1080, "height": 1920, field: bad_value}
    asset = rules.register_managed_video(
        source,
        title="Clip",
        origin="generated-clip",
        project_id="p",
        job_id="j",
        clip_id="c",
        metadata=metadata,
    )
    assert getattr(asset, field) is None


def test_temporary_or_missing_media_cannot_be_registered(tmp_path) -> None:
    db = Database(tmp_path / "db.sqlite3")
    rules = LibraryRules(db, tmp_path / "library")
    partial = tmp_path / "render.mp4.partial"
    partial.write_bytes(b"unfinished")
    with pytest.raises(ValueError, match="published"):
        rules.register_file(partial, title="Bad", media_type="video/mp4", origin="manual-import", folder_id="00000000-0000-0000-0000-000000000001")
    assert db.list_assets() == []


def test_visual_concept_skips_pronoun_contractions_for_named_entities() -> None:
    assert visual_concept("It's the natural progression, you know, GW, CIA.") == "CIA"
    assert visual_concept("The Beatles changed popular music.") == "The Beatles"


def test_video_overlay_resolution_requires_manual_asset_opt_in_and_excludes_project_media(tmp_path) -> None:
    db = Database(tmp_path / "db.sqlite3")
    rules = LibraryRules(db, tmp_path / "library")
    manual_path = tmp_path / "eligible.png"
    manual_path.write_bytes(b"approved still")
    eligible = rules.register_file(
        manual_path, title="Campaign graphic", media_type="image/png", origin="manual-import",
        folder_id="00000000-0000-0000-0000-000000000001", triggers=["campaign"], policy="prefer",
    ).model_copy(update={"video_overlay_eligible": True})
    db.save_asset(eligible)
    generated = asset("generated", "Campaign generated output", "required", ["campaign"])
    generated.origin = "generated-clip"
    generated.video_overlay_eligible = True
    db.save_asset(generated)
    same_project = asset("project", "Campaign source", "required", ["campaign"])
    same_project.source_project_id = "project-1"
    same_project.video_overlay_eligible = True
    db.save_asset(same_project)

    selected = rules.resolve_video_overlay("campaign", exclude_project_id="project-1")

    assert selected.asset and selected.asset.id == eligible.id
    assert selected.asset_path and selected.asset_path.is_file()
    assert {item["assetId"] for item in rules.explain("campaign", video_overlay=True).rejected} >= {generated.id}
    excluded = rules.resolve_video_overlay("campaign", exclude_project_id="project-1", exclude_blob_id=eligible.blob_id)
    assert excluded.asset is None


def test_legacy_asset_and_job_overlay_policy_defaults_off() -> None:
    old_asset = asset("legacy", "Old clip", "required", ["music"])
    assert old_asset.video_overlay_eligible is False
    old_job = Job(
        id="old-job", project_id="old-project", mode="clip", state="complete", stage="complete",
        stage_label="Ready", progress=100, style="serious",
    )
    assert old_job.library_overlays_enabled is False


def test_title_match_explanation_names_title_and_keeps_deterministic_score(tmp_path) -> None:
    db = Database(tmp_path / "db.sqlite3")
    candidate = asset("title", "Campaign Graphic", "neutral", [])
    db.save_asset(candidate)

    result = LibraryRules(db, tmp_path / "library").explain("campaign graphic")

    assert result.selected and result.selected.id == candidate.id
    assert result.score == 20
    assert result.matched_triggers == []
    assert "matched title" in result.reason
    assert "reserved placement" not in result.reason


def test_title_match_explanation_names_title_and_keeps_deterministic_score(tmp_path) -> None:
    db = Database(tmp_path / "db.sqlite3")
    candidate = asset("title", "Campaign Graphic", "neutral", [])
    db.save_asset(candidate)

    result = LibraryRules(db, tmp_path / "library").explain("campaign graphic")

    assert result.selected and result.selected.id == candidate.id
    assert result.score == 20
    assert result.matched_triggers == []
    assert "matched title" in result.reason
    assert "reserved placement" not in result.reason
