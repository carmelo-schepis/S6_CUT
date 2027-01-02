from __future__ import annotations

import asyncio
import copy
import inspect
import json
import hashlib
import logging
import math
import os
import shutil
import threading
import time
import uuid
import zipfile
from collections import defaultdict, deque
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from . import media as media_module
from .config import Settings
from .database import Database
from .library import LibraryRules, ResolvedVisual, visual_concept
from .media import (
    ALLOWED_VIDEO_SUFFIXES, IMAGE_SUFFIXES,
    DownloadStalled, MediaError, available, download_youtube, probe, render_clip,
    _metadata_text, sha256_file, transcribe, transcription_cache_key, youtube_import_metadata, youtube_import_title,
)
from .models import (
    Asset, CaptionCue, Clip, ContentFormat, EditingPresentationConfig, Job, ProcessingMode, ProcessingStep, ProvenanceRecord, ScoreBreakdown, YouTubeMetadataUpdate, now_iso,
)
from .seo_titles import SEO_PROMPT_VERSION, SEO_TITLE_RULES, fallback_clip_title, normalize_seo_description, normalize_seo_title, project_name_is_auto, source_context_title
from .editing_presets import manifest_summary, normalize_editing_presentation, sanitize_for_uncaptioned_path
from .hook_text import HOOK_TEXT_RULES, hook_text_clips, hook_text_schema, local_hook_text, normalize_hook_text, provider_json_index
from .providers import ProfileService, ProviderError, ollama_model_missing, provider_runtime_message
from .security import confined, redact, safe_archive_title, safe_filename
from .selection import Candidate, _score, _timed_words, candidate_quality, clip_from_candidate, select_candidates, select_music_candidates

logger = logging.getLogger(__name__)
_MUSIC_TRANSCRIPTION_CONTEXT_SECONDS = 30.0


def _music_transcription_duration(video_duration: float, has_selected_track: bool, maximum_duration: float) -> float:
    """Return the recognition timeline, with bounded song context beyond video."""
    try:
        video_duration = float(video_duration)
    except (TypeError, ValueError):
        video_duration = 0.0
    if not math.isfinite(video_duration):
        video_duration = 0.0
    video_duration = max(0.0, video_duration)

    try:
        maximum_duration = float(maximum_duration)
    except (TypeError, ValueError):
        maximum_duration = video_duration
    if not math.isfinite(maximum_duration):
        maximum_duration = video_duration + (_MUSIC_TRANSCRIPTION_CONTEXT_SECONDS if has_selected_track else 0.0)
    maximum_duration = max(video_duration, maximum_duration)

    if not has_selected_track:
        return video_duration
    return min(video_duration + _MUSIC_TRANSCRIPTION_CONTEXT_SECONDS, maximum_duration)



def _validate_music_windows(
    clips: list[Clip], planning_duration: float, minimum: float, maximum: float, *,
    allow_identical: bool = True,
) -> None:
    """Validate music clip windows, rejecting non-finite persisted boundaries."""
    if not all(math.isfinite(value) for value in (planning_duration, minimum, maximum)):
        raise MediaError("Music boundary limits must be finite numbers")
    windows: list[tuple[float, float]] = []
    for clip in clips:
        start, end = float(clip.start), float(clip.end)
        if not math.isfinite(start) or not math.isfinite(end):
            raise MediaError(f"Clip {clip.index} has a non-finite saved boundary; retry planning before rendering")
        duration = end - start
        if not math.isfinite(duration):
            raise MediaError(f"Clip {clip.index} has an invalid saved duration; retry planning before rendering")
        if start < -1e-6 or end > planning_duration + 1e-6 or duration < minimum - 1e-6 or duration > maximum + 1e-6:
            raise MediaError(f"Clip {clip.index} falls outside the requested {minimum:g}-{maximum:g}s bounds or source timeline")
        windows.append((start, end))
    if not allow_identical and len(windows) != len(set(windows)):
        raise MediaError("Keep voice clips must use distinct narration windows; completed outputs were kept.")
    previous_end = 0.0
    for start, end in sorted(set(windows)):
        if start < previous_end - 1e-6:
            raise MediaError(f"Clip starting at {start:.2f}s overlaps the previous window ending at {previous_end:.2f}s")
        previous_end = end

def _probe_detail(metadata: dict[str, Any]) -> str:
    details: list[str] = []
    duration = metadata.get("duration")
    try:
        duration_value = float(duration)
    except (TypeError, ValueError):
        duration_value = 0.0
    if math.isfinite(duration_value) and duration_value > 0:
        details.append(f"{duration_value:.1f}s")
    dimensions = _displayed_dimensions(metadata)
    if dimensions:
        details.append(f"{dimensions[0]}×{dimensions[1]}")
    try:
        frame_rate = float(metadata.get("frame_rate"))
    except (TypeError, ValueError):
        frame_rate = 0.0
    if math.isfinite(frame_rate) and frame_rate > 0:
        details.append(f"{frame_rate:g} fps")
    if not details:
        return "Source validated"
    detail = f"Source validated — {details[0]}"
    if len(details) > 1:
        detail += f" at {' / '.join(details[1:])}"
    return detail


def _displayed_dimensions(metadata: dict[str, Any]) -> tuple[int, int] | None:
    values: list[int] = []
    for key in ("width", "height"):
        try:
            value = float(metadata.get(key))
        except (TypeError, ValueError):
            return None
        if not math.isfinite(value) or value <= 0 or not value.is_integer():
            return None
        values.append(int(value))
    try:
        rotation = float(metadata.get("rotation") or 0)
    except (TypeError, ValueError):
        rotation = 0.0
    if math.isfinite(rotation) and int(rotation) % 180:
        values.reverse()
    return values[0], values[1]


def _displayed_aspect_ratio(metadata: dict[str, Any]) -> float | None:
    dimensions = _displayed_dimensions(metadata)
    if not dimensions:
        return None
    try:
        sample_aspect_ratio = float(metadata.get("sample_aspect_ratio") or 1.0)
        rotation = float(metadata.get("rotation") or 0)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(sample_aspect_ratio) or sample_aspect_ratio <= 0 or not math.isfinite(rotation):
        return None
    if rotation % 180:
        sample_aspect_ratio = 1.0 / sample_aspect_ratio
    return (dimensions[0] / dimensions[1]) * sample_aspect_ratio


def _source_quality_warnings(metadata: dict[str, Any]) -> list[str]:
    dimensions = _displayed_dimensions(metadata)
    if not dimensions:
        return []
    width, height = dimensions
    short_edge = min(width, height)
    if short_edge <= 360:
        return [f"Source is {width}×{height} ({metadata.get('video_codec') or 'unknown'}); output resolution does not restore detail missing from 360p-or-lower media."]
    if short_edge < 720:
        return [f"Source is {width}×{height}; output resolution will be higher, but genuine source detail remains below 720p."]
    return []


def _semantic_clip_title(project_name: str, clip: Clip) -> str:
    """Create a bounded, safe title from the opening meaningful transcript."""
    phrase = " ".join((clip.opening_line or "").split()).strip(" .,!?:;-")
    phrase = "".join(char for char in phrase if ord(char) >= 32)
    if not phrase or phrase.casefold() == f"cut {clip.index:02d}".casefold():
        return f"{project_name} — Cut {clip.index:02d}"[:200]
    phrase = phrase[:72].rstrip()
    return f"{project_name} — {phrase} · Cut {clip.index:02d}"[:200]


def _openrouter_fallback_warning(error: Exception, service: str) -> str:
    reason = " ".join(redact(provider_runtime_message(error, service)).split()).strip(" .")
    return f"{service} API failed: {reason}. Continuing with deterministic local planning."


def resolve_batch_target(requested: int, batch_mode: str, source_duration: float) -> tuple[int, str | None]:
    """Keep the requested count; actual shortage is determined by the planner."""
    if not math.isfinite(source_duration) or source_duration <= 0:
        raise MediaError("A valid FFprobe source duration is required to resolve the batch target")
    return requested, None


def _persisted_batch_target(value: object) -> int | None:
    """Return a canonical batch target from a job or private checkpoint field.

    Private JSON may deserialize whole-number targets as floats; those caps must
    be honored during recovery the same as the integer values the planner wrote.
    Anything else (fractions, strings, bools, non-finite or out-of-range numbers)
    is not a cap the planner could have written, so the target is re-resolved.
    """
    if isinstance(value, bool):
        return None
    if isinstance(value, float) and math.isfinite(value) and value.is_integer():
        value = int(value)
    if isinstance(value, int) and 0 <= value <= 500:
        return value
    return None


def _coerce_progress_byte_count(value: Any) -> int | None:
    """Map a progress payload byte field to a safe integer, rejecting non-finite garbage."""
    if value is None or isinstance(value, bool):
        return None
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(number) or number < 0:
        return None
    try:
        whole = int(number)
    except OverflowError:
        return None
    return whole if whole <= (1 << 62) else None


def _coerce_progress_rate(value: Any) -> float | None:
    """Map a progress rate field to a finite non-negative float, or None when unusable."""
    if value is None or isinstance(value, bool):
        return None
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number if math.isfinite(number) and number >= 0 else None


def _coerce_progress_percent(value: float | None) -> float | None:
    if value is None or not math.isfinite(value):
        return None
    return max(0.0, min(100.0, value))


def _private_tint_opacity(value: object, *, default: int = 0) -> int:
    """Parse tint opacity from persisted job JSON without aborting render recovery."""
    if isinstance(value, bool):
        return default
    if isinstance(value, float) and math.isfinite(value) and value.is_integer():
        value = int(value)
    if isinstance(value, int) and 0 <= value <= 100:
        return value
    return default


def _spread_temporal_items(items, requested: int):
    if requested <= 0:
        return []
    if len(items) <= requested:
        return items
    if requested == 1:
        return [items[len(items) // 2]]
    indexes = [round(index * (len(items) - 1) / (requested - 1)) for index in range(requested)]
    return [items[index] for index in indexes]


def _high_volume_smart_candidates(words: list[dict[str, Any]], style: str, requested: int, minimum: float, maximum: float, source_duration: float):
    """Search timed transcript windows, allowing overlap and spreading selections across them."""
    if (
        requested < 1 or not all(math.isfinite(value) for value in (minimum, maximum, source_duration))
        or minimum <= 0 or maximum < minimum or source_duration <= 0
    ):
        return []
    timed = [
        word for word in _timed_words(words)
        if float(word["start"]) < source_duration and float(word["end"]) <= source_duration
    ]
    if not timed:
        return []
    target = (minimum + maximum) / 2
    candidates_by_start: dict[float, tuple[float, float, list[dict[str, Any]]]] = {}
    for start_index in range(len(timed)):
        word_start = float(timed[start_index]["start"])
        # Floor to the supported tenth-second boundary: this preserves the full
        # first word and guarantees selected starts are actually >=0.1s apart.
        start_bucket = math.floor((word_start + 1e-9) * 10) / 10
        if start_bucket in candidates_by_start:
            continue
        start = start_bucket
        # Gather time-only endpoints first. Quality-gate the closest endpoint to
        # the target before trying alternatives; rescanning/tokenizing every
        # growing transcript segment made long Smart sources needlessly costly.
        endpoints: list[int] = []
        target_position = None
        for end_index in range(start_index, len(timed)):
            end = float(timed[end_index]["end"])
            duration = end - start
            if duration > maximum:
                break
            if duration >= minimum:
                if target_position is None and duration >= target:
                    target_position = len(endpoints)
                endpoints.append(end_index)
        if not endpoints:
            continue

        left = target_position - 1 if target_position is not None else len(endpoints) - 1
        right = target_position if target_position is not None else len(endpoints)
        while left >= 0 or right < len(endpoints):
            if left < 0:
                end_index = endpoints[right]
                right += 1
            elif right >= len(endpoints):
                end_index = endpoints[left]
                left -= 1
            else:
                left_end = float(timed[endpoints[left]]["end"])
                right_end = float(timed[endpoints[right]]["end"])
                if abs(left_end - start - target) <= abs(right_end - start - target):
                    end_index = endpoints[left]
                    left -= 1
                else:
                    end_index = endpoints[right]
                    right += 1
            end = float(timed[end_index]["end"])
            segment = timed[start_index:end_index + 1]
            eligible, _, _ = candidate_quality(segment)
            if eligible:
                candidates_by_start[start_bucket] = (start, end, segment)
                break

    candidates = sorted(candidates_by_start.values(), key=lambda candidate: (candidate[0], candidate[1]))
    # Score only the temporally sampled outputs; scores do not affect high-volume
    # selection, so scoring every capacity candidate is wasted work on long sources.
    candidates = _spread_temporal_items(candidates, requested)
    return [Candidate(start, end, segment, _score(segment, style, target)) for start, end, segment in candidates]


def _high_volume_shortfall(requested: int, valid_windows: int, source_duration: float, window_kind: str):
    """Apply the under-30-minute fallback only after a planner proves a shortage."""
    if source_duration < 1800:
        effective = min(requested, 300, valid_windows)
        reason = (
            f"Requested {requested}; FFprobe validated a {source_duration:.1f}s source under 30 minutes and "
            f"the {window_kind} planner found {valid_windows} valid windows. The short-source fallback "
            f"uses min(requested, 300, valid windows), so the effective target is {effective}."
        )
    else:
        effective = min(requested, valid_windows)
        reason = (
            f"Requested {requested}; FFprobe validated a {source_duration:.1f}s source and the {window_kind} "
            f"planner found only {valid_windows} valid windows, so the effective target is {effective}."
        )
    return effective, reason


class QueueFullError(RuntimeError):
    pass


class SwitchFastError(RuntimeError):
    pass


class ProjectDeletingError(RuntimeError):
    pass


class RetiredScriptJobError(RuntimeError):
    pass


class ChecklistShapeError(RuntimeError):
    """A checklist is missing a step its pipeline requires.

    `str()` of this reaches the customer's banner through `job.error`, so it
    carries no job id or step id — those go to the log at the raise site. The
    condition is a defect rather than anything the customer got wrong, and a
    fresh run rebuilds the checklist (see `_repair_step_shape`), so the message
    says that plainly instead of naming internals.
    """

    def __init__(self, job_id: str, step_id: str) -> None:
        super().__init__("This project could not be processed because its progress checklist did not match its pipeline. Start it again to rebuild the checklist.")
        self.job_id, self.step_id = job_id, step_id


def job_processing_mode(job: Job, private: dict[str, Any]) -> ProcessingMode:
    """Resolved processing mode: private snapshot first, public record next, legacy jobs default to smart."""
    value = private.get("processing_mode") or job.processing_mode or "smart"
    return value if value in {"fast", "smart"} else "smart"


def job_allows_provider(job: Job, private: dict[str, Any]) -> bool:
    """Either durable copy can veto cloud use, including after checkpoint recovery."""
    return job.execution_policy != "engine_only" and private.get("execution_policy") != "engine_only"


def job_uses_ollama(job: Job) -> bool:
    """True when the user chose the Ollama endpoint for this job instead of OpenRouter."""
    return job.execution_policy == "ollama"


def job_provider_name(job: Job) -> str:
    return "Ollama" if job_uses_ollama(job) else "OpenRouter"


def job_content_format(job: Job, private: dict[str, Any]) -> ContentFormat:
    value = private.get("content_format") or job.content_format or "short"
    return value if value in {"short", "long"} else "short"


def uses_fast_pipeline(processing_mode: str | None, content_format: str | None) -> bool:
    """Whether a clip job renders through the fast path.

    Long form always does, whatever processing mode was requested. Every caller
    that builds a checklist or routes a job must ask this one question: when the
    creation route, the checklist builder and the processor disagreed, a
    long-form Smart job was given the smart checklist and then run through the
    fast renderer, which asks for a 'plan' step the smart checklist lacks.
    """
    return content_format == "long" or processing_mode == "fast"


def job_uses_fast_pipeline(job: Job, private: dict[str, Any]) -> bool:
    if job.source_profile == "music":
        return False
    high_volume_smart_landscape = (
        private.get("batch_mode", job.batch_mode) == "high_volume"
        and job_content_format(job, private) == "long"
        and job_processing_mode(job, private) == "smart"
    )
    return uses_fast_pipeline(job_processing_mode(job, private), job_content_format(job, private)) and not high_volume_smart_landscape


def _assign_music_treatments(job: Job, private: dict[str, Any], save) -> None:
    """Persist balanced clip-local treatment before the first Music render."""
    assignments = private.setdefault("music_treatments", {})
    if not isinstance(assignments, dict):
        assignments = private["music_treatments"] = {}
    ordered = sorted(job.clips, key=lambda clip: (clip.index, clip.id))
    grayscale_count = len(ordered) // 2
    changed = False
    for position, clip in enumerate(ordered):
        treatment = assignments.get(clip.id) or clip.music_treatment
        if treatment not in {"color", "grayscale"}:
            treatment = "grayscale" if position < grayscale_count else "color"
            changed = True
        if assignments.get(clip.id) != treatment or clip.music_treatment != treatment:
            assignments[clip.id] = treatment
            clip.music_treatment = treatment
            changed = True
        top_text = private.get("music_top_text") or None
        if clip.music_top_text != top_text:
            clip.music_top_text = top_text
            changed = True
    if changed or ordered:
        save(job, private)


def can_retry_import(job: Job, private: dict[str, Any]) -> bool:
    """Whether this job's source or selected song import can be re-run.

    The Workspace offers Retry import from this answer rather than inferring it
    from the project's source kind. The two could disagree — a project marked
    youtube whose job holds no url — and the customer then got a 409 from the
    one control the failure screen offered them.
    """
    return job.mode == "clip" and bool(private.get("url") or (job.source_profile == "music" and private.get("music_track_url"))) and job.state in {"failed", "stalled", "cancelled_kept"}


def _youtube_creator_name(value: object) -> str | None:
    return _metadata_text(value, 120)


def centered_partial_fill_eligible(job: Job, private: dict[str, Any], metadata: dict[str, Any]) -> bool:
    """Opt-in layout for authoritative YouTube landscape sources in Shorts."""
    if (
        job.mode != "clip" or job.style not in {"serious", "hype"}
        or getattr(job, "source_profile", "speech") == "music" or private.get("source_profile") == "music"
        or job_content_format(job, private) != "short"
        or private.get("aspect_ratio") != "9:16"
        or private.get("source_kind") != "youtube"
        or not private.get("url")
    ):
        return False
    aspect_ratio = _displayed_aspect_ratio(metadata)
    return bool(aspect_ratio and abs(aspect_ratio / (16 / 9) - 1) <= 0.02)


def youtube_creator_credit(job: Job, private: dict[str, Any]) -> str | None:
    """Return the bounded YouTube credit used by both preview and export."""
    if not private.get("url") or job_content_format(job, private) != "short":
        return None
    # A missing channel is still explicitly identified as a YouTube source;
    # this avoids silently dropping attribution from a valid short while never
    # presenting arbitrary malformed metadata as a creator name.
    creator = _youtube_creator_name(private.get("youtube_creator")) or "YouTube"
    return f"Source: {creator}"


def _consume_youtube_sidecar(source: Path) -> None:
    try:
        source.with_suffix(".info.json").unlink(missing_ok=True)
    except OSError:
        pass


def _source_clip_visual_metadata(visual: ResolvedVisual, duration: float) -> tuple[list[tuple[Path, float, float]], list[ProvenanceRecord]]:
    """Return only source-clip overlays and provenance that will be rendered.

    Source clips no longer use generated text cards. A personal-library asset is
    recorded only when its resolved file exists and the render window is long
    enough for the same overlay branch to composite it.
    """
    if not visual.asset or not visual.asset_path or not visual.asset_path.exists() or duration <= 1:
        return [], []
    overlay = (visual.asset_path, .65, min(3.4, duration - .2))
    provenance = ProvenanceRecord(
        id=str(uuid.uuid4()), provider="personal-library", licence=visual.asset.licence,
        attribution=visual.asset.attribution or visual.asset.title, query=visual.label,
        match_reason=visual.match_reason, content_hash=visual.asset.content_hash,
    )
    return [overlay], [provenance]


def _reviewed_caption_words_for_clip(private: dict[str, Any], clip: Clip) -> list[dict[str, Any]] | None:
    """Return the validated, clip-relative cues for the saved review revision."""
    overrides = private.get("caption_overrides")
    override = overrides.get(clip.id) if isinstance(overrides, dict) else None
    if not isinstance(override, dict) or override.get("revision") != clip.caption_revision:
        return None
    from .captions import normalize_and_validate

    snapshot = private.get("presentation")
    presentation = snapshot.get("caption") if isinstance(snapshot, dict) and snapshot.get("version") in {1, 2} else None
    cues, findings = normalize_and_validate(
        list(override.get("cues") or []), clip.duration,
        aspect=str(private.get("aspect_ratio") or "9:16"),
        presentation=presentation if presentation in {"smart_speech_v1", "smart_speech_v2"} else None,
    )
    if any(item["severity"] == "error" for item in findings):
        return None
    return [{"text": cue["text"], "start": float(cue["start"]), "end": float(cue["end"])} for cue in cues]


def _render_words_for_clip(private: dict[str, Any], clip: Clip, transcript_words: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Prefer the current reviewed caption revision over generated transcript cues."""
    reviewed = _reviewed_caption_words_for_clip(private, clip)
    if reviewed is not None:
        return [
            {**word, "start": word["start"] + clip.start, "end": word["end"] + clip.start}
            for word in reviewed
        ]
    local_words = media_module.caption_words_for_clip(transcript_words, clip.start, clip.end)
    return [
        {**word, "start": float(word["start"]) + clip.start, "end": float(word["end"]) + clip.start}
        for word in local_words
    ]


def _creator_render_kwargs(render, credit: str | None) -> dict[str, str]:
    if not credit:
        return {}
    try:
        parameters = inspect.signature(render).parameters.values()
    except (TypeError, ValueError):
        return {}
    if any(parameter.name == "creator_credit" or parameter.kind == inspect.Parameter.VAR_KEYWORD for parameter in parameters):
        return {"creator_credit": credit}
    return {}


def _subscribe_render_kwargs(render, config: dict[str, Any] | None) -> dict[str, Any]:
    try:
        parameters = inspect.signature(render).parameters.values()
    except (TypeError, ValueError):
        return {}
    if any(parameter.name == "subscribe_animation" or parameter.kind == inspect.Parameter.VAR_KEYWORD for parameter in parameters):
        return {"subscribe_animation": config}
    return {}


def _music_render_kwargs(render, theme: str, top_text: str | None, treatment: str | None, lyric_animation: str | None = None, hook_text_format: str | None = None) -> dict[str, Any]:
    try:
        parameters = inspect.signature(render).parameters.values()
    except (TypeError, ValueError):
        return {}
    accepts_any = any(parameter.kind == inspect.Parameter.VAR_KEYWORD for parameter in parameters)
    accepted = {parameter.name for parameter in parameters}
    values = {"music_theme": theme, "music_top_text": top_text, "music_treatment": treatment}
    # Additive options are sent only when they differ from the legacy/plain
    # defaults, so older render adapters and recorded call shapes are unchanged.
    if lyric_animation and lyric_animation != "legacy":
        values["music_lyric_animation"] = lyric_animation
    if hook_text_format and hook_text_format != "plain":
        values["music_hook_text_format"] = hook_text_format
    return values if accepts_any else {name: value for name, value in values.items() if name in accepted}


def _compatible_render_kwargs(render, values: dict[str, Any]) -> dict[str, Any]:
    """Retain accepted keyword options for legacy render adapters and test doubles."""
    try:
        parameters = inspect.signature(render).parameters.values()
    except (TypeError, ValueError):
        return values
    if any(parameter.kind == inspect.Parameter.VAR_KEYWORD for parameter in parameters):
        return values
    accepted = {parameter.name for parameter in parameters if parameter.kind in {inspect.Parameter.POSITIONAL_OR_KEYWORD, inspect.Parameter.KEYWORD_ONLY}}
    return {name: value for name, value in values.items() if name in accepted}


def _centered_partial_fill_kwargs(render, enabled: bool) -> dict[str, bool]:
    """Pass the additive layout flag only to renderers that support it."""
    try:
        parameters = inspect.signature(render).parameters.values()
    except (TypeError, ValueError):
        return {}
    if any(parameter.name == "centered_partial_fill" or parameter.kind == inspect.Parameter.VAR_KEYWORD for parameter in parameters):
        return {"centered_partial_fill": enabled}
    return {}


def _presentation_render_kwargs(render, private: dict[str, Any]) -> dict[str, str]:
    """Pass a durable presentation choice only to compatible renderers.

    Historical jobs have no snapshot and intentionally retain renderer defaults.
    """
    snapshot = private.get("presentation")
    choice = snapshot.get("caption") if isinstance(snapshot, dict) and snapshot.get("version") in {1, 2} else None
    if choice not in {"smart_speech_v1", "smart_speech_v2"}:
        return {}
    try:
        parameters = inspect.signature(render).parameters.values()
    except (TypeError, ValueError):
        return {}
    if any(parameter.name == "presentation" or parameter.kind == inspect.Parameter.VAR_KEYWORD for parameter in parameters):
        return {"presentation": choice}
    return {}


def _editing_render_kwargs(render, private: dict[str, Any], source_profile: str = "speech") -> dict[str, Any]:
    """Pass the saved editing-style snapshot only to renderers that accept it.

    Jobs created without a choice (and every historical job) send nothing, so
    recorded call shapes and renderer defaults are unchanged. Music carries the
    shared picture filter only; its lyric look lives in ``music_presentation``.
    """
    value = normalize_editing_presentation(private.get("editing_presentation"))
    if value is None:
        return {}
    if source_profile == "music":
        value = {"version": value["version"], "video_filter": value["video_filter"]}
    try:
        parameters = inspect.signature(render).parameters.values()
    except (TypeError, ValueError):
        return {}
    if any(parameter.name == "editing_presentation" or parameter.kind == inspect.Parameter.VAR_KEYWORD for parameter in parameters):
        return {"editing_presentation": value}
    return {}


def _reaction_policy_render_kwargs(render, private: dict[str, Any], source_profile: str, subtitles_enabled: bool) -> dict[str, str]:
    """Enable the versioned automatic reaction policy only for eligible new speech jobs."""
    policy = private.get("reaction_policy")
    if source_profile != "speech" or not subtitles_enabled or policy != {"version": 1, "name": "ironic_v1"}:
        return {}
    try:
        parameters = inspect.signature(render).parameters.values()
    except (TypeError, ValueError):
        return {}
    if any(parameter.name == "reaction_policy" or parameter.kind == inspect.Parameter.VAR_KEYWORD for parameter in parameters):
        return {"reaction_policy": "ironic_v1", "source_profile": source_profile}
    return {}


def _format_render_kwargs(render, content_format: str) -> dict[str, str]:
    """Pass the content format only to renderers that accept it.

    Mirrors `_creator_render_kwargs`: editor and test render adapters from
    older jobs take a narrower signature, and a render is not worth losing to
    an unexpected keyword.
    """
    try:
        parameters = inspect.signature(render).parameters.values()
    except (TypeError, ValueError):
        return {}
    if any(parameter.name == "content_format" or parameter.kind == inspect.Parameter.VAR_KEYWORD for parameter in parameters):
        return {"content_format": content_format}
    return {}


def probe_source(job: Job, private: dict[str, Any], source: Path, settings: Settings):
    if job_content_format(job, private) == "long":
        return probe(source, settings, max_seconds=settings.max_long_source_seconds)
    return probe(source, settings)


def _saved_source_metadata(private: dict[str, Any]) -> dict[str, Any] | None:
    """Return saved FFprobe metadata only when its source duration is usable."""
    metadata = private.get("source_metadata")
    if not isinstance(metadata, dict):
        return None
    try:
        duration = float(metadata["duration"])
    except (KeyError, TypeError, ValueError, OverflowError):
        return None
    return metadata if math.isfinite(duration) and duration > 0 else None


def _media_fn(name: str):
    fn = getattr(media_module, name, None)
    if not callable(fn):
        raise MediaError(f"{name} is not available in this engine runtime")
    return fn


# DO-NOT-CHANGE: see DO-NOT-CHANGE/INVARIANTS.md
# job state machine, staged publication, immutable sources, and the outer
# failure guard that preserves already-published clips are hard invariants


def _singularise(label: str) -> str:
    """`3 fast cuts ready` reads correctly; `1 fast cuts ready` does not.
    Only the counted noun in these fixed labels is adjusted."""
    for plural, singular in (("clips", "clip"), ("cuts", "cut")):
        if plural in label:
            return label.replace(plural, singular, 1)
    return label

class JobManager:
    def __init__(self, db: Database, rules: LibraryRules, profiles: ProfileService, settings: Settings):
        self.db = db
        self.rules = rules
        self.profiles = profiles
        self.settings = settings
        self.queue: asyncio.Queue[str] = asyncio.Queue(maxsize=settings.max_queued_jobs)
        self.workers: list[asyncio.Task[None]] = []
        self.recovery_task: asyncio.Task[None] | None = None
        self.job_locks: defaultdict[str, threading.Lock] = defaultdict(threading.Lock)
        self.active_workers = 0
        self._active_lock = threading.Lock()
        self._queued_ids: set[str] = set()
        self._running_ids: set[str] = set()
        self._pending_order: deque[str] = deque()
        self._queue_lock = threading.Lock()
        self._deleting_projects: set[str] = set()
        self._deletion_lock = threading.RLock()
        self._state_lock = threading.RLock()
        self._pending_retry_rollbacks: dict[str, tuple[Job, Project | None]] = {}

    async def start(self) -> None:
        if self.workers:
            return
        for index in range(self.settings.job_workers):
            self.workers.append(asyncio.create_task(self._worker(index), name=f"s6-worker-{index}"))
        recovered: list[str] = []
        for job in reversed(self.db.list_jobs()):
            if job.mode == "script":
                self._terminalize_retired_script(job)
                continue
            if job.state not in {"queued", "active", "recovered"}:
                continue
            job.state = "recovered"
            job.stage_label = "Recovered after engine restart"
            self._save(job)
            recovered.append(job.id)
        if recovered:
            self.recovery_task = asyncio.create_task(self._feed_recovered(recovered), name="s6-recovery-feeder")
        # Repair legacy/committed-but-unlinked publications once on startup.  The
        # backfill is idempotent, so repeated startups never duplicate assets.
        self.repair_publications()
        self.prune_retained_jobs()

    def repair_publications(self) -> int:
        """Backfill missing automatic Library assets for completed clips.

        Legacy completed clips, or clips whose blob promotion committed but whose
        transaction was interrupted, get exactly one linked asset created from
        their stable (origin, project, job, clip) identity.  Idempotent by
        construction: the unique asset identity index reuses an existing asset
        instead of creating ``Cut 01 (2)``.

        Returns the number of assets backfilled.
        """
        repaired = 0
        for job in self.db.list_jobs():
            if job.mode == "script":
                continue
            job, backfilled, _ = self.db.backfill_missing_assets(job)
            private = self.db.get_job_private(job.id)
            for clip in list(job.clips):
                if clip.state != "complete" or clip.library_asset_id or not clip.output_name:
                    continue
                output = self.settings.data_path / "jobs" / job.id / "clips" / clip.output_name
                if not output.is_file():
                    continue
                try:
                    probe(output, self.settings)
                    job, _, _ = self._publish_output(job, clip, output, private)
                    backfilled += 1
                except Exception as exc:
                    job.warnings.append(f"Could not repair legacy output {clip.index}: {redact(str(exc))}")
            if backfilled:
                self._save(job, private)
                repaired += backfilled
        return repaired

    async def _feed_recovered(self, job_ids: list[str]) -> None:
        for job_id in job_ids:
            while self.queue.full():
                await asyncio.sleep(.1)
            await self.enqueue(job_id, tolerate_full=True)

    async def stop(self) -> None:
        if self.recovery_task:
            self.recovery_task.cancel()
            await asyncio.gather(self.recovery_task, return_exceptions=True)
            self.recovery_task = None
        for worker in self.workers:
            worker.cancel()
        if self.workers:
            await asyncio.gather(*self.workers, return_exceptions=True)
        self.workers.clear()

    async def enqueue(self, job_id: str, *, tolerate_full: bool = False) -> None:
        job = self.db.get_job(job_id)
        if job and job.mode == "script":
            raise RetiredScriptJobError("Legacy jobs are read-only and cannot be queued")
        while True:
            with self._queue_lock:
                if job_id in self._queued_ids:
                    return
                try:
                    self.queue.put_nowait(job_id)
                except asyncio.QueueFull:
                    if not tolerate_full:
                        raise QueueFullError("The local render queue is full. Wait for an active job or raise S6_MAX_QUEUED_JOBS.")
                else:
                    self._queued_ids.add(job_id)
                    self._pending_order.append(job_id)
                    return
            await asyncio.sleep(.1)

    def queue_position(self, job_id: str) -> int | None:
        with self._queue_lock:
            try:
                return list(self._pending_order).index(job_id) + 1
            except ValueError:
                return None

    async def _worker(self, _: int) -> None:
        while True:
            job_id = await self.queue.get()
            with self._queue_lock:
                self._queued_ids.discard(job_id)
                self._running_ids.add(job_id)
                try:
                    self._pending_order.remove(job_id)
                except ValueError:
                    pass
            try:
                await asyncio.to_thread(self._process, job_id)
            finally:
                with self._queue_lock:
                    self._running_ids.discard(job_id)
                self.queue.task_done()

    def _terminalize_retired_script(self, job: Job) -> None:
        """Stop interrupted legacy Script jobs without discarding saved outputs."""
        if job.state in {"complete", "failed", "partial", "cancelled_kept"}:
            return
        completed_at = now_iso()
        for step in job.steps:
            if step.status in {"pending", "active"}:
                step.status = "failed" if step.status == "active" else "skipped"
                step.detail = "Legacy job was not resumed"
                step.completed_at = completed_at
                step.started_at = step.started_at or completed_at
        job.state, job.stage = "failed", "failed"
        job.stage_label = "Legacy job stopped"
        job.error = "This legacy job was not resumed. Existing project records and outputs remain available for download and export."
        self._save(job)

    def _project_is_deleting(self, project_id: str) -> bool:
        with self._deletion_lock:
            return project_id in self._deleting_projects

    # DO-NOT-CHANGE: always syncs linked Project.state and writes jobs/<id>/state.json
    def _save(self, job: Job, private: dict[str, Any] | None = None, *, _check_deleting: bool = True) -> None:
        if _check_deleting and self._project_is_deleting(job.project_id):
            return
        with self._state_lock:
            current = self.db.get_job(job.id)
            # A project deletion waits on the job lock before removing records. A
            # stale worker can still hold an in-memory Job afterwards; never let its
            # final checkpoint recreate the deleted row through the database upsert.
            if not current:
                return
            persisted = job
            if current.state == "cancelled_kept" and job.state != "cancelled_kept" and not (private or {}).get("retry_import"):
                job.state = "cancelled_kept"
                job.stage = current.stage
                job.stage_label = current.stage_label
                job.error = current.error
                job.steps = current.steps
                # Stop & keep can land between a download callback and this save.
                job.download_progress = current.download_progress
            elif current.state == "paused" and job.state == "active":
                # Keep the worker's in-memory job active so a later checkpoint after
                # Resume cannot re-persist a stale "paused" state over "queued".
                persisted = job.model_copy(update={"state": "paused", "stage_label": current.stage_label})
            persisted.updated_at = now_iso()
            if persisted is not job:
                job.updated_at = persisted.updated_at
            self.db.save_job(persisted, private)
            project = self.db.get_project(persisted.project_id)
            if project and (project.latest_job_id is None or project.latest_job_id == persisted.id):
                project.state = persisted.state
                project.updated_at = persisted.updated_at
                self.db.save_project(project)
            directory = self.settings.data_path / "jobs" / persisted.id
            directory.mkdir(parents=True, exist_ok=True)
            temp = directory / "state.json.tmp"
            temp.write_text(persisted.model_dump_json(by_alias=True, indent=2), encoding="utf-8")
            os.replace(temp, directory / "state.json")

    def _restore_retry_snapshot(
        self,
        previous_job: Job,
        previous_project: Project | None = None,
        *,
        raise_on_db_error: bool = False,
        only_if_queued: bool = False,
    ) -> None:
        """Roll back a retry transition in SQLite first, then best-effort refresh state.json."""
        with self._state_lock:
            restored_job = False
            try:
                current = self.db.get_job(previous_job.id)
                if not current:
                    self._pending_retry_rollbacks.pop(previous_job.id, None)
                    return
                should_restore_job = (
                    current.state == "queued"
                    if only_if_queued
                    else (current.state != previous_job.state or current.updated_at != previous_job.updated_at)
                )
                if should_restore_job:
                    self.db.save_job(previous_job)
                    restored_job = True
            except Exception as exc:
                self._pending_retry_rollbacks[previous_job.id] = (previous_job, previous_project)
                logger.warning("Could not restore job state during retry rollback for %s: %s", previous_job.id, redact(str(exc)))
                if raise_on_db_error:
                    raise
                return
            try:
                project = self.db.get_project(previous_job.project_id)
                if project and (project.latest_job_id is None or project.latest_job_id == previous_job.id):
                    target_state = previous_project.state if previous_project is not None else previous_job.state
                    target_updated = previous_project.updated_at if previous_project is not None else previous_job.updated_at
                    if project.state != target_state or project.updated_at != target_updated:
                        project.state = target_state
                        project.updated_at = target_updated
                        self.db.save_project(project)
            except Exception as exc:
                self._pending_retry_rollbacks[previous_job.id] = (previous_job, previous_project)
                logger.warning("Could not restore project state during retry rollback for %s: %s", previous_job.id, redact(str(exc)))
                if raise_on_db_error:
                    raise
                return
            self._pending_retry_rollbacks.pop(previous_job.id, None)
            if restored_job or not only_if_queued:
                try:
                    directory = self.settings.data_path / "jobs" / previous_job.id
                    directory.mkdir(parents=True, exist_ok=True)
                    temp = directory / "state.json.tmp"
                    temp.write_text(previous_job.model_dump_json(by_alias=True, indent=2), encoding="utf-8")
                    os.replace(temp, directory / "state.json")
                except OSError as exc:
                    logger.warning("Could not refresh state.json during retry rollback for %s: %s", previous_job.id, redact(str(exc)))

    def _apply_pending_retry_rollback(self, job_id: str, *, raise_on_db_error: bool = True) -> None:
        """Finish a deferred rollback if a prior rollback hit a transient SQLite failure."""
        pending = self._pending_retry_rollbacks.get(job_id)
        if not pending:
            return
        with self._queue_lock:
            scheduled = job_id in self._queued_ids or job_id in self._running_ids
        if scheduled:
            self._pending_retry_rollbacks.pop(job_id, None)
            return
        previous_job, previous_project = pending
        current = self.db.get_job(job_id)
        if not current:
            self._pending_retry_rollbacks.pop(job_id, None)
            return
        project = self.db.get_project(previous_job.project_id)
        project_needs_restore = (
            project is not None
            and (project.latest_job_id is None or project.latest_job_id == previous_job.id)
            and project.state == "queued"
        )
        if current.state != "queued" and not project_needs_restore:
            self._pending_retry_rollbacks.pop(job_id, None)
            return
        self._restore_retry_snapshot(previous_job, previous_project, raise_on_db_error=raise_on_db_error, only_if_queued=True)

    def reconcile_pending_retry_rollbacks(self, job_id: str | None = None) -> None:
        """Best-effort flush of deferred retry rollbacks on read paths once SQLite recovers."""
        if not self._pending_retry_rollbacks:
            return
        targets = [job_id] if job_id is not None else list(self._pending_retry_rollbacks)
        for target_id in targets:
            if target_id not in self._pending_retry_rollbacks:
                continue
            with self._queue_lock:
                if target_id in self._queued_ids or target_id in self._running_ids:
                    self._pending_retry_rollbacks.pop(target_id, None)
                    continue
            lock = self.job_locks[target_id]
            if not lock.acquire(blocking=False):
                continue
            try:
                with self._state_lock:
                    self._apply_pending_retry_rollback(target_id, raise_on_db_error=False)
            except Exception as exc:
                logger.warning("Could not reconcile deferred retry rollback for %s: %s", target_id, redact(str(exc)))
            finally:
                lock.release()

    def _stage(self, job: Job, stage: str, label: str, progress: float, *, current: int = 0, total: int = 0, private: dict[str, Any] | None = None) -> None:
        job.state = "active"
        job.stage = stage
        job.stage_label = label
        job.progress = progress
        job.current_item = current
        job.total_items = total
        self._save(job, private)

    def _cooperate(self, job: Job) -> bool:
        while True:
            if self._project_is_deleting(job.project_id):
                return False
            current = self.db.get_job(job.id)
            if not current:
                return False
            if current.state == "paused":
                time.sleep(.4)
                continue
            if current.state == "cancelled_kept":
                job.state = current.state
                job.stage = current.stage
                job.stage_label = current.stage_label
                job.steps = current.steps
                return False
            return True

    # ------------------------------------------------------------------
    #  Structured processing checklist
    # ------------------------------------------------------------------

    def _step_by_id(self, job: Job, step_id: str) -> ProcessingStep:
        for step in job.steps:
            if step.id == step_id:
                return step
        logger.error("Job %s has no processing step %r; its checklist does not match its pipeline", job.id, step_id)
        raise ChecklistShapeError(job.id, step_id)

    def _apply_step(self, job: Job, step: ProcessingStep, *, status: str, detail: str | None = None, current: int | None = None, total: int | None = None, started_at: str | None = None, completed_at: str | None = None) -> None:
        """In-memory mutation shared by every step transition helper."""
        step.status = status
        if detail is not None:
            step.detail = detail
        if current is not None:
            step.current_item = current
        if total is not None:
            step.total_items = total
        if started_at is not None:
            step.started_at = step.started_at or started_at
        if completed_at is not None:
            step.started_at = step.started_at or completed_at
            step.completed_at = completed_at
        elif status in {"complete", "skipped", "failed"}:
            timestamp = now_iso()
            step.started_at = step.started_at or timestamp
            step.completed_at = step.completed_at or timestamp
        elif status == "active":
            step.completed_at = None
            step.started_at = step.started_at or now_iso()

    def _sync_legacy(self, job: Job, step: ProcessingStep, *, label: str | None = None, progress: float | None = None) -> None:
        """Keep the compatibility stage fields consistent with the active step."""
        job.state = "active"
        job.stage = step.id
        if label is not None:
            job.stage_label = label
        if progress is not None:
            job.progress = progress
        if step.current_item is not None:
            job.current_item = step.current_item
        if step.total_items is not None:
            job.total_items = step.total_items

    def start_step(self, job: Job, step_id: str, *, detail: str | None = None, label: str | None = None, progress: float | None = None, current: int | None = None, total: int | None = None, private: dict[str, Any] | None = None) -> None:
        """Mark a step active (idempotent) while enforcing at most one active step."""
        step = self._step_by_id(job, step_id)
        if step.status in {"complete", "skipped", "failed"}:
            # Terminal outcomes are never reverted by ordinary processing; an
            # explicit retry is the only reset path. Refresh progress detail only.
            self._apply_step(job, step, status=step.status, detail=detail, current=current, total=total)
            self._sync_legacy(job, step, label=label, progress=progress)
            self._save(job, private)
            return
        active = next((other for other in job.steps if other.id != step.id and other.status == "active"), None)
        if active:
            raise RuntimeError(f"Cannot start step {step_id!r} while step {active.id!r} is still active")
        self._apply_step(job, step, status="active", detail=detail, current=current, total=total)
        self._sync_legacy(job, step, label=label, progress=progress)
        self._save(job, private)

    def complete_step(self, job: Job, step_id: str, *, detail: str | None = None, current: int | None = None, total: int | None = None, label: str | None = None, progress: float | None = None, private: dict[str, Any] | None = None) -> None:
        step = self._step_by_id(job, step_id)
        self._apply_step(job, step, status="complete", detail=detail, current=current, total=total)
        if label is not None or progress is not None:
            self._sync_legacy(job, step, label=label, progress=progress)
        self._save(job, private)

    def skip_step(self, job: Job, step_id: str, *, detail: str | None = None, private: dict[str, Any] | None = None) -> None:
        step = self._step_by_id(job, step_id)
        self._apply_step(job, step, status="skipped", detail=detail)
        self._save(job, private)

    def fail_step(self, job: Job, step_id: str, *, detail: str | None = None, private: dict[str, Any] | None = None) -> None:
        step = self._step_by_id(job, step_id)
        self._apply_step(job, step, status="failed", detail=detail)
        self._save(job, private)

    def _fast_steps(self) -> list[ProcessingStep]:
        return [
            ProcessingStep(id="source", label="Source received"),
            ProcessingStep(id="probe", label="Video validated"),
            ProcessingStep(id="plan", label="Cut points planned"),
            ProcessingStep(id="render", label="Clips rendered and saved"),
            ProcessingStep(id="verify", label="Outputs verified"),
            ProcessingStep(id="ready", label="Project ready"),
        ]

    def _smart_steps(self, use_openrouter: bool = False, source_profile: str = "speech", include_hook_text: bool = False, preserve_voice: bool = False, provider_name: str = "OpenRouter") -> list[ProcessingStep]:
        music = source_profile == "music"
        provider_step = ProcessingStep(id="openrouter", label="Provider bypassed for music profile" if music else f"{provider_name} planning")
        if not use_openrouter:
            timestamp = now_iso()
            provider_step.status = "skipped"
            provider_step.detail = "Music profile stays local; provider planning skipped" if music else "No connected provider; used local planning"
            provider_step.started_at = provider_step.completed_at = timestamp
        steps = [
            ProcessingStep(id="source", label="Source received"),
            ProcessingStep(id="probe", label="Video validated"),
            *([ProcessingStep(id="music_track", label="Background song prepared")] if music else []),
            ProcessingStep(id="audio", label="Audio prepared"),
            ProcessingStep(id="transcribe", label="Narration words timed" if preserve_voice else "Music words timed" if music else "Speech transcribed"),
            provider_step,
            ProcessingStep(id="local_planning", label="Narration moments planned" if preserve_voice else "Lyric windows planned" if music else "Local planning fallback"),
            ProcessingStep(id="select", label="Narration moments selected" if preserve_voice else "Lyric windows selected" if music else "Complete moments selected"),
            ProcessingStep(id="boundaries", label="Clip boundaries verified"),
            ProcessingStep(id="render", label="Clips rendered and saved"),
            ProcessingStep(id="verify", label="Outputs verified"),
            ProcessingStep(id="ready", label="Project ready"),
        ]
        if include_hook_text:
            steps.insert(steps.index(next(item for item in steps if item.id == "render")), ProcessingStep(id="hook_text", label="Hook text written"))
        return steps

    @staticmethod
    def _mark_proven(step: ProcessingStep | None, as_of: str) -> None:
        if step and step.status == "pending":
            step.status = "complete"
            step.started_at = step.started_at or as_of
            step.completed_at = as_of

    def _restore_proven_steps(self, job: Job, private: dict[str, Any], as_of: str) -> None:
        """For older active jobs, restore only steps provable from persisted records."""
        if job.mode == "script":
            raise RetiredScriptJobError("Legacy jobs cannot be reconciled")
        by_id = {step.id: step for step in job.steps}
        mode = job_processing_mode(job, private)
        source_path = Path(str(private.get("source_path") or ""))
        if source_path.is_file():
            self._mark_proven(by_id.get("source"), as_of)
        if isinstance(private.get("source_metadata"), dict):
            self._mark_proven(by_id.get("probe"), as_of)
        if private.get("transcript"):
            self._mark_proven(by_id.get("transcribe"), as_of)
            audio_step = by_id.get("audio")
            audio_path = self.settings.data_path / "jobs" / job.id / "transcription" / "audio-16k.wav"
            if audio_path.is_file():
                self._mark_proven(audio_step, as_of)
            elif audio_step and audio_step.status == "pending":
                audio_step.status = "skipped"
                audio_step.detail = "Legacy transcript exists; audio preparation history unavailable"
                audio_step.started_at = audio_step.completed_at = as_of
        if job.clips:
            if mode == "fast":
                self._mark_proven(by_id.get("plan"), as_of)
            else:
                for step_id in ("local_planning", "select", "boundaries"):
                    self._mark_proven(by_id.get(step_id), as_of)
        render_step = by_id.get("render")
        if render_step and job.clips:
            verified_done = [
                clip for clip in job.clips
                if clip.state == "complete" and clip.output_name
                and (self.settings.data_path / "jobs" / job.id / "clips" / clip.output_name).is_file()
            ]
            render_step.current_item = len(verified_done)
            render_step.total_items = len(job.clips)

    def _init_steps(self, job: Job, private: dict[str, Any]) -> None:
        """Create the mode-specific checklist once, restoring only provable work.

        Legacy jobs without steps stay empty until their resolved processing
        mode is known (first processing); complete jobs are left untouched so
        the UI can render a compact legacy summary instead of fabricated history.
        """
        if job.mode == "script":
            raise RetiredScriptJobError("Legacy jobs cannot be reconciled")
        if job.steps or job.state == "complete":
            return
        as_of = job.updated_at
        job.steps = self._fast_steps() if job_uses_fast_pipeline(job, private) else self._smart_steps(bool(private.get("use_openrouter")), job.source_profile, provider_name=job_provider_name(job), include_hook_text=job.hook_text_enabled, preserve_voice=job.music_audio_mode.value == "replace_music_keep_voice")
        self._restore_proven_steps(job, private, as_of)
        self._save(job, private)

    def _reset_steps_for_retry(self, job: Job, *, recheck_boundaries: bool = False) -> None:
        """Retry resets only the render/output/project steps the retried work re-runs."""
        done = sum(1 for clip in job.clips if clip.state == "complete")
        total = len(job.clips)
        for step in job.steps:
            if step.id in ({"render", "verify", "ready", "boundaries"} if recheck_boundaries else {"render", "verify", "ready"}):
                step.status = "pending"
                step.detail = "Retrying failed outputs"
                step.started_at = None
                step.completed_at = None
                if total:
                    step.current_item = done
                    step.total_items = total
        if job.steps:
            job.progress = 0
            job.current_item = done
            job.total_items = total

    def _required_step_ids(self, job: Job, private: dict[str, Any]) -> set[str]:
        """The step ids the pipeline this job actually runs through will ask for.

        Read from the same builders the checklist is created from, so the shape
        on disk and the processor cannot drift apart again.
        """
        if job_uses_fast_pipeline(job, private):
            return {step.id for step in self._fast_steps()}
        return {step.id for step in self._smart_steps(bool(private.get("use_openrouter")), job.source_profile, provider_name=job_provider_name(job), include_hook_text=job.hook_text_enabled, preserve_voice=job.music_audio_mode.value == "replace_music_keep_voice")}

    def _repair_step_shape(self, job: Job, private: dict[str, Any]) -> None:
        """Rebuild a checklist persisted in the wrong shape for its pipeline.

        A long-form Smart job written before the pipeline decision was unified
        holds the eleven-step smart checklist yet renders through the fast path,
        which asks for a 'plan' step that checklist does not contain. Nothing
        reshaped it afterwards: `_init_steps` only builds when there are no
        steps at all, retry-import re-pends statuses and `_reset_steps_for_retry`
        touches render/verify/ready, so every attempt raised the same error.
        Rebuild the right checklist and restore whatever the job can prove.
        """
        if job.mode == "script":
            raise RetiredScriptJobError("Legacy jobs cannot be reconciled")
        if not job.steps or job.state == "complete":
            return
        if {step.id for step in job.steps} == self._required_step_ids(job, private):
            return
        as_of = job.updated_at
        job.steps = self._fast_steps() if job_uses_fast_pipeline(job, private) else self._smart_steps(bool(private.get("use_openrouter")), job.source_profile, provider_name=job_provider_name(job), include_hook_text=job.hook_text_enabled, preserve_voice=job.music_audio_mode.value == "replace_music_keep_voice")
        # Replays nothing: published clips keep the render counters they earned.
        self._restore_proven_steps(job, private, as_of)
        self._save(job, private)

    def _reconcile_steps(self, job: Job, private: dict[str, Any]) -> None:
        """Initialize legacy steps and detect retries triggered outside the control path."""
        if job.mode == "script":
            raise RetiredScriptJobError("Legacy jobs cannot be reconciled")
        self._init_steps(job, private)
        self._repair_step_shape(job, private)
        preserve_voice = job.source_profile == "music" and job.music_audio_mode.value == "replace_music_keep_voice"
        if preserve_voice and job.clips and job.state == "recovered":
            self._reset_steps_for_retry(job, recheck_boundaries=True)
            self._save(job, private)
        elif job.steps and any(clip.state == "queued" for clip in job.clips):
            render_step = next((step for step in job.steps if step.id == "render"), None)
            if render_step and render_step.status == "complete":
                self._reset_steps_for_retry(job, recheck_boundaries=preserve_voice)
                self._save(job, private)

    @staticmethod
    def _transcript_detail(transcript: dict[str, Any], *, source_duration: float | None = None, music: bool = False, narration: bool = False) -> str:
        words = transcript.get("words") or []
        segments = transcript.get("segments") or []
        decoded_ends: list[float] = []
        for word in words:
            if "end" not in word:
                continue
            try:
                end = float(word["end"])
            except (TypeError, ValueError):
                continue
            if math.isfinite(end):
                decoded_ends.append(end)
        duration = max(decoded_ends, default=0.0)
        if music or narration:
            subject = "narration" if narration else "music"
            note = "" if narration else "; lyric coverage is not guaranteed"
            detail = f"{len(words)} {subject} word timings · decoded through {duration:.0f}s"
            if source_duration is None or not math.isfinite(source_duration) or source_duration <= 0:
                return f"{detail} (timeline coverage unavailable){note}"
            coverage = min(100.0, duration / source_duration * 100) if duration > 0 else 0.0
            return f"{detail} of {source_duration:.0f}s ({coverage:.0f}% timeline){note}"
        if segments:
            return f"{len(segments)} segments · {duration:.0f}s processed"
        return f"{len(words)} words · {duration:.0f}s processed"

    def _finish_render_steps(self, job: Job, private: dict[str, Any], successful: list[Clip], failed: list[Clip], output_dir: Path, noun: str, ready_label: str) -> None:
        total = len(job.clips)
        job.planned_count = total
        job.successful_count = len(successful)
        if failed and not successful:
            self.fail_step(job, "render", detail=f"All {len(failed)} {noun} failed", private=private)
            render_step = self._step_by_id(job, "render")
            render_step.current_item, render_step.total_items = 0, total
        else:
            detail = f"{len(successful)} of {total} rendered" + (f"; {len(failed)} failed" if failed else "")
            self.complete_step(job, "render", detail=detail, current=len(successful), total=total, private=private)
        verified = [
            clip for clip in job.clips
            if clip.state == "complete" and clip.library_asset_id and clip.output_name
            and (output_dir / clip.output_name).is_file()
            and self.db.validate_clip_asset_relationship(clip, self.db.get_asset(clip.library_asset_id)) is None
        ]
        missing = [
            clip for clip in job.clips
            if clip.state == "complete" and not (clip.output_name and (output_dir / clip.output_name).is_file())
        ]
        if missing:
            job.warnings.append(f"{len(missing)} recorded output(s) missing from disk.")
        if verified:
            parts = [f"{len(verified)} of {total} outputs verified"]
            if failed:
                parts.append(f"{len(failed)} failed")
            if missing:
                parts.append(f"{len(missing)} missing")
            self.complete_step(job, "verify", detail="; ".join(parts), current=len(verified), total=total, private=private)
        else:
            self.fail_step(job, "verify", detail="No outputs produced", private=private)
            verify_step = self._step_by_id(job, "verify")
            verify_step.current_item, verify_step.total_items = 0, total
        job.state = "complete" if successful and not failed else "partial" if successful else "failed"
        job.stage = "complete" if successful else "failed"
        job.stage_label = f"{len(successful)} {_singularise(ready_label) if len(successful) == 1 else ready_label}" if successful else "No clips rendered"
        job.progress = 100
        if failed:
            job.warnings.append(f"{len(failed)} {noun} failed independently and can be retried.")
        if job.state in {"complete", "partial"}:
            self.complete_step(job, "ready", detail="Project ready" + (" (partial)" if failed else ""), private=private)
        else:
            self.fail_step(job, "ready", detail="Project failed", private=private)

    # ------------------------------------------------------------------
    #  Pipelines
    # ------------------------------------------------------------------

    # DO-NOT-CHANGE: outer guard — on failure mark job failed/partial but NEVER
    # roll back clips that were already published
    def _process(self, job_id: str) -> None:
        lock = self.job_locks[job_id]
        if not lock.acquire(blocking=False):
            return
        with self._active_lock:
            self.active_workers += 1
        try:
            job = self.db.get_job(job_id)
            private = self.db.get_job_private(job_id) if job else {}
            if not job:
                return
            if job.mode == "script":
                self._terminalize_retired_script(job)
                return
            if job.state in {"complete", "cancelled_kept"}:
                return
            # The retry override authorizes only the cancelled -> queued save.
            # Once a worker owns the queued checkpoint, later stops must win.
            if private.pop("retry_import", None):
                self._save(job, private)
            self._reconcile_steps(job, private)
            if job.mode == "clip":
                self._process_clip(job, private)
            else:
                self._terminalize_retired_script(job)
        except media_module.TranscriptionCancelled:
            return
        except DownloadStalled:
            # _source() has already persisted the actionable stalled state and
            # partial-download metadata. Do not downgrade it to generic failed.
            return
        except Exception as exc:  # scoped outer guard preserves already-published clips
            logger.exception("Job %s failed: %s", job_id, redact(str(exc)))
            job = self.db.get_job(job_id)
            if job:
                successful = any(clip.state == "complete" for clip in job.clips)
                job.state = "partial" if successful else "failed"
                job.stage = "failed"
                job.stage_label = "Stopped with recoverable work" if successful else "Project failed"
                job.error = redact(str(exc))
                active = next((step for step in job.steps if step.status == "active"), None)
                if active:
                    self._apply_step(job, active, status="failed", detail=redact(str(exc)))
                elif not isinstance(exc, ChecklistShapeError):
                    # A checklist that lacks the step the pipeline asked for has
                    # no step to blame: marking the first pending one failed put
                    # the message on an unrelated row ("Audio prepared" for a
                    # missing 'plan'). The job state already reports the failure.
                    pending = next((step for step in job.steps if step.status == "pending"), None)
                    if pending:
                        self._apply_step(job, pending, status="failed", detail=redact(str(exc)))
                self._save(job)
        finally:
            with self._active_lock:
                self.active_workers -= 1
            lock.release()

    # DO-NOT-CHANGE: source is registered as an immutable project-source Library asset
    # and project.source_blob_id is set; sources are never modified in place
    def _register_source(self, job: Job, private: dict[str, Any], source: Path) -> None:
        metadata = _saved_source_metadata(private)
        if metadata is None:
            metadata = probe_source(job, private, source, self.settings)
        project = self.db.get_project(job.project_id)
        title = str(private.get("youtube_title") or "YouTube source") if private.get("url") else (project.name if project else source.stem)
        publication_folder, _ = self._publication_folder(job)
        asset = self.rules.register_managed_video(
            source, title=title, origin="project-source", project_id=job.project_id,
            job_id=job.id, metadata=metadata, folder_id=publication_folder,
            content_hash=str(private["source_hash"]) if private.get("source_hash") else None,
        )
        private["source_hash"] = asset.content_hash
        job.source_blob_id = asset.blob_id
        if project and project.source_blob_id != asset.blob_id:
            project.source_blob_id = asset.blob_id
            project.updated_at = now_iso()
            self.db.save_project(project)

    def _resolve_batch_target(self, job: Job, private: dict[str, Any], source_duration: float) -> int:
        existing = _persisted_batch_target(private.get("effective_target", job.effective_target))
        if existing is not None:
            return existing
        project = self.db.get_project(job.project_id)
        requested = int(private.get("count", project.requested_count if project else 1))
        mode = str(private.get("batch_mode", job.batch_mode))
        target, explanation = resolve_batch_target(requested, mode, source_duration)
        private["effective_target"] = target
        private["cap_explanation"] = explanation
        job.batch_mode = mode if mode in {"standard", "high_volume"} else "standard"
        job.effective_target = target
        job.cap_explanation = explanation
        if project:
            project.batch_mode = job.batch_mode
            project.effective_target = target
            project.cap_explanation = explanation
            project.updated_at = now_iso()
            self.db.save_project(project)
        self._save(job, private)
        return target

    def _publication_folder(self, job: Job) -> tuple[str, str | None]:
        """Resolve the folder for the next output publication.

        The worker always uses the immutable job snapshot; when the selected
        business folder was archived or removed, outputs fall back to Unsorted
        with a visible job warning instead of failing the render.
        """
        effective, warning = self.db.validate_publication_folder(job.library_folder_id, job)
        if warning and warning not in job.warnings:
            job.warnings.append(warning)
        return effective, warning

    # DO-NOT-CHANGE: staged publication — resolve folder, hash+promote blob, atomic DB commit;
    # re-publishing the same (origin, project, job, clip) identity must reuse, never duplicate
    def _publish_output(self, job: Job, clip: Clip, output: Path, private: dict[str, Any]) -> tuple[Job, Clip, Asset]:
        """Atomically publish one validated clip output to the Clip Board and Media Library.

        Staged publication protocol:
          1. resolve the effective business folder (archived/removed -> Unsorted + warning);
          2. hash the validated output and atomically promote it into the content-addressed
             blob store (hard link when possible, copy fallback otherwise);
          3. commit the linked Clip record (final fields incl. ``library_asset_id``), the
             automatic Asset record, durable blob references, and the job checkpoint in one
             SQLite transaction.

        Only after the transaction commits is the clip considered published, so the
        workspace event stream can never expose a ready clip without its Library asset.
        Recovery is idempotent: re-publishing the same stable (origin, project, job,
        clip) identity reuses the existing asset and blob instead of duplicating them.
        """
        effective_folder_id, _ = self._publication_folder(job)
        try:
            output_metadata = probe(output, self.settings)
            width, height = int(output_metadata["width"]), int(output_metadata["height"])
        except MediaError:
            width, height = {"9:16": (1080, 1920), "1:1": (1080, 1080), "16:9": (1920, 1080), "4:5": (1080, 1350)}[str(private["aspect_ratio"])]
        project = self.db.get_project(job.project_id)
        if clip.title:
            title, title_source = clip.title, clip.title_source or "auto"
        else:
            # Rule-based title: no "YouTube import" placeholder and no cut number.
            # A name the user typed is still the best context; an auto name is not.
            context = source_context_title(project, private) if project_name_is_auto(project) or not project else project.name
            used = {str(item.title).casefold() for item in job.clips if item.title and item.id != clip.id}
            title, title_source = fallback_clip_title(clip, context, used), "auto"
        if self._project_is_deleting(job.project_id):
            raise media_module.TranscriptionCancelled("Project was deleted before output publication")
        origin = "generated-clip"

        digest = sha256_file(output)
        _, relative = self.rules._publish_blob(output, digest)
        asset = Asset(
            id=str(uuid.uuid4()), title=title[:200], title_source=title_source, description=clip.youtube_description or "", media_type="video/mp4",
            filename=output.name, content_hash=digest, blob_id=digest,
            origin=origin, folder_id=effective_folder_id,
            source_project_id=job.project_id, source_job_id=job.id, source_clip_id=clip.id,
            duration_seconds=clip.duration, width=width, height=height,
            aspect_ratio=str(private["aspect_ratio"]), tags=[], triggers=[], policy="neutral",
            licence="Generated from user-supplied or authorised source",
        )
        published_at = now_iso()
        applied_credit = youtube_creator_credit(job, private)
        clip = clip.model_copy(update={
            "state": "complete", "output_name": output.name, "title": title, "title_source": title_source,
            "creator_credit": applied_credit,
            "width": width, "height": height, "folder_id": effective_folder_id,
            "published_at": published_at, "selected": True, "error": None,
        })
        published = sum(1 for item in job.clips if item.state == "complete" and item.id != clip.id) + 1
        job.planned_count = len(job.clips)
        job.successful_count = published
        render_step = next((step for step in job.steps if step.id == "render"), None)
        if render_step:
            self._apply_step(job, render_step, status="active", detail=f"{published} of {len(job.clips)} rendered and saved", current=published, total=len(job.clips))
        job.current_item = published
        formats = [extension for extension in ("ass", "srt", "vtt") if output.with_suffix(f".{extension}").is_file()]
        # This private manifest is committed by publish_clip_output in the same
        # transaction as the clip/blob/asset relationship. Files alone are never
        # public capability; public_job signs only committed manifest entries.
        manifests = private.setdefault("caption_artifacts", {})
        manifests[clip.id] = {
            "revision": clip.caption_revision,
            "run_id": (private.get("caption_rerender") or {}).get("run_id"),
            "output_name": output.name,
            "formats": formats,
            "burned": bool(private.get("burn_subtitles", job.burn_subtitles)),
            "embedded": bool(private.get("embed_subtitles", job.embed_subtitles)),
            "updated_at": now_iso(),
        }
        # A Pause or stop-keep that lands while this clip was rendering exists
        # only in the database row: the in-memory job still says "active", and
        # publication commits the job checkpoint directly (database.py step 6),
        # so it never passes through _save()'s precedence and would silently
        # restart the job. The render loop's next _cooperate() would then read
        # "active" and render every remaining clip.
        #
        # The output still publishes and the clip/asset transaction is untouched,
        # but the checkpoint defers to the control exactly as _save() does. The
        # state lock keeps a control from landing between this read and the commit.
        with self._state_lock:
            current = self.db.get_job(job.id)
            checkpoint = job
            if current and current.state == "cancelled_kept" and job.state != "cancelled_kept" and not private.get("retry_import"):
                job.state = current.state
                job.stage = current.stage
                job.stage_label = current.stage_label
                job.error = current.error
                job.steps = current.steps
            elif current and current.state == "paused" and job.state == "active":
                # Only the saved row says paused; see _save() for why the worker stays active.
                checkpoint = job.model_copy(update={"state": "paused", "stage_label": current.stage_label})
            published_job, clip, asset = self.db.publish_clip_output(checkpoint, clip, asset, relative, output.stat().st_size, private=private)
        return published_job.model_copy(update={"state": job.state, "stage_label": job.stage_label}), clip, asset

    def _download_progress(self, job: Job, private: dict[str, Any], update: dict[str, Any]) -> None:
        if self._project_is_deleting(job.project_id):
            return
        with self._state_lock:
            current = self.db.get_job(job.id)
            if not current:
                return
            # A downloader may emit one more progress line after Stop & keep; ignore
            # it so the UI keeps the stopped_partial row instead of a live download.
            if current.state == "cancelled_kept" and not (private or {}).get("retry_import"):
                return
            phase = str(update.get("phase") or "downloading")
            # A live downloader update must not undo a Pause made while it was running.
            if current.state == "paused" and phase not in {"stalled", "failed", "complete"}:
                return
            previous = job.download_progress
            downloaded = _coerce_progress_byte_count(update.get("downloaded_bytes"))
            if downloaded is None:
                downloaded = previous.downloaded_bytes if previous else 0
            elif phase == "connecting" and downloaded == 0 and previous:
                downloaded = previous.downloaded_bytes
            if "total_bytes" in update:
                if update["total_bytes"] is None and phase == "downloading":
                    total = None
                elif update["total_bytes"] is not None:
                    coerced_total = _coerce_progress_byte_count(update.get("total_bytes"))
                    total = coerced_total if coerced_total is not None else (previous.total_bytes if previous else None)
                else:
                    total = previous.total_bytes if previous else None
            else:
                total = previous.total_bytes if previous else None
            if total is not None and downloaded > total:
                total = downloaded
            if update.get("percent") is not None:
                percent = _coerce_progress_percent(_coerce_progress_rate(update.get("percent")))
            elif total:
                percent = _coerce_progress_percent((downloaded / total) * 100)
            else:
                percent = None
            from .models import DownloadProgress
            progress = DownloadProgress(
                downloaded_bytes=downloaded, total_bytes=total, percent=percent,
                phase=phase if phase in {"queued", "connecting", "downloading", "stalled", "retrying", "stopped_partial", "failed", "complete"} else "downloading",
                last_progress_at=now_iso() if phase != "stalled" else (previous.last_progress_at if previous else now_iso()),
                speed_bytes_per_second=_coerce_progress_rate(update.get("speed_bytes_per_second")),
                eta_seconds=_coerce_progress_rate(update.get("eta_seconds")),
                message=str(update.get("message"))[:500] if update.get("message") else None,
                resumable=True,
            )
            job.download_progress = progress
            music_download = bool(update.get("music_track"))
            if phase == "stalled":
                job.state, job.stage, job.stage_label = "stalled", "music_track" if music_download else "source", "Background song download stalled" if music_download else "YouTube download stalled"
            elif phase not in {"complete", "failed"}:
                job.state, job.stage, job.stage_label = "active", "music_track" if music_download else "source", "Downloading background song" if music_download else "Downloading YouTube source"
                if percent is not None:
                    job.progress = min(20 if music_download else 15, 5 + percent * (0.15 if music_download else 0.1))
            self._save(job, private, _check_deleting=False)

    def _music_track_source(self, job: Job, private: dict[str, Any]) -> Path | None:
        """Resolve, validate, and persist the selected immutable soundtrack."""
        snapshot = job.music_track
        if snapshot:
            private.setdefault("music_track_asset_id", snapshot.asset_id)
            private.setdefault("music_track_speed", snapshot.speed)
        selected = any(private.get(key) for key in ("music_track_path", "music_track_asset_id", "music_track_url"))
        music_step = next((step for step in job.steps if step.id == "music_track"), None)
        if not selected:
            if music_step and music_step.status in {"pending", "active"}:
                self.skip_step(job, "music_track", detail="No optional background song selected", private=private)
            return None
        asset_id = private.get("music_track_asset_id")
        asset = self.db.get_asset(str(asset_id)) if asset_id else None
        path_value = private.get("music_track_path")
        track = Path(str(path_value)) if path_value else None
        relative = self.db.blob_relative_path(asset.blob_id) if asset else None
        if relative:
            durable_track = confined(self.settings.data_path, *relative.split("/"))
            if durable_track.is_file():
                track = durable_track
        if track is None or not track.is_file():
            if asset_id or private.get("music_track_hash") or not private.get("music_track_url"):
                raise MediaError("The selected background song is missing from its saved Media Library asset; restore the song before retrying")
            if music_step is None:
                position = next((index + 1 for index, step in enumerate(job.steps) if step.id == "probe"), len(job.steps))
                job.steps.insert(position, ProcessingStep(id="music_track", label="Background song prepared"))
            job.download_progress = None
            self.start_step(job, "music_track", detail="Downloading and validating the selected YouTube song", label="Preparing background song", progress=7, private=private)
            target = self.settings.data_path / "jobs" / job.id / "source" / "background.mp3"
            track = _media_fn("download_youtube_audio")(
                str(private["music_track_url"]), target, self.settings,
                progress_callback=lambda update: self._download_progress(job, private, {**update, "music_track": True}),
                cancellation_callback=lambda: not self._cooperate(job), max_seconds=self.settings.max_source_seconds,
            )
        digest = sha256_file(track)
        expected_hash = private.get("music_track_hash") or (asset.content_hash if asset else None)
        if expected_hash and digest != expected_hash:
            raise MediaError("The selected background song failed its saved content-hash check")
        metadata = _media_fn("probe_audio")(track, self.settings)
        if float(metadata["duration"]) > self.settings.max_source_seconds:
            raise MediaError(f"Background song exceeds the {self.settings.max_source_seconds}-second duration limit")
        if asset is None:
            # Older jobs have only a transient pathname. Promote those tracks
            # before retention can remove their only copy.
            _media_fn("validate_audio_track")(
                track, self.settings, max_seconds=self.settings.max_source_seconds,
                cancellation_callback=lambda: not self._cooperate(job),
            )
            title = _media_fn("downloaded_audio_title")(track) if private.get("music_track_url") else None
            folder_id, _ = self._publication_folder(job)
            asset = self.rules.register_file(
                track, title=title or str(private.get("music_track_title") or "Background song"),
                media_type="audio/mpeg", origin="manual-import", folder_id=folder_id,
                content_hash=digest, filename="background.mp3", metadata={"duration": metadata["duration"]},
            )
        from .models import MusicTrackSnapshot
        kind = "youtube" if private.get("music_track_url") else "upload"
        job.music_track = MusicTrackSnapshot(asset_id=asset.id, title=asset.title, source=kind, speed=float(private.get("music_track_speed", 1.0)))
        private.update({"music_track_asset_id": asset.id, "music_track_hash": digest,
                        "music_track_title": asset.title, "music_track_source": kind})
        project = self.db.get_project(job.project_id)
        if project and project.music_track != job.music_track:
            project.music_track = job.music_track
            self.db.save_project(project)
        music_step = next((step for step in job.steps if step.id == "music_track"), None)
        if music_step and music_step.status in {"pending", "active"}:
            self.complete_step(job, "music_track", detail="Selected song validated and saved to the Media Library", private=private)
        else:
            self._save(job, private)
        return track

    def _source(self, job: Job, private: dict[str, Any]) -> Path:
        if not private.get("source_kind"):
            project = self.db.get_project(job.project_id)
            if project:
                private["source_kind"] = project.source_kind
        source_path = private.get("source_path")
        if not source_path or not Path(str(source_path)).is_file():
            project = self.db.get_project(job.project_id)
            blob_id = job.source_blob_id or (project.source_blob_id if project else None)
            relative = self.db.blob_relative_path(blob_id) if blob_id else None
            if relative:
                restored = confined(self.settings.data_path, *relative.split("/"))
                if restored.is_file():
                    private["source_path"] = str(restored)
        if private.get("source_path"):
            source = Path(private["source_path"])
            if source.is_file():
                if private.get("url") and ("youtube_title" not in private or "youtube_creator" not in private):
                    imported = youtube_import_metadata(source, consume=False)
                    if imported:
                        private["youtube_title"] = imported.get("title") or private.get("youtube_title") or "YouTube source"
                        if imported.get("creator"):
                            private["youtube_creator"] = imported["creator"]
                if private.get("url"):
                    project = self.db.get_project(job.project_id)
                    creator = _youtube_creator_name(private.get("youtube_creator")) or (project.source_creator if project else None)
                    if creator:
                        private["youtube_creator"] = creator
                    title = str(private.get("youtube_title") or "").strip() or None
                    if title == "YouTube source":
                        title = None
                    if project and (project.source_creator != creator or (title and project.source_title != title) or (title and project.name_is_auto and project.name != " ".join(title.split())[:160].rstrip())):
                        project.source_creator = creator
                        if title:
                            project.source_title = title[:200]
                            if project.name_is_auto:
                                project.name = " ".join(title.split())[:160].rstrip() or project.name
                        project.updated_at = now_iso()
                        self.db.save_project(project)
                self._register_source(job, private, source)
                self.complete_step(job, "source", detail="Source received, validated, and added to library", private=private)
                if private.get("url"):
                    _consume_youtube_sidecar(source)
                return source
        if private.get("url"):
            self.start_step(job, "source", detail="Preparing authorised YouTube import", label="Preparing YouTube import", progress=5, private=private)
            target_dir = self.settings.data_path / "jobs" / job.id / "source"
            self._download_progress(job, private, {"phase": "retrying" if private.get("retry_import") else "connecting", "message": "Resuming retained partial download" if private.get("retry_import") else "Connecting to YouTube"})
            kwargs: dict[str, Any] = {"progress_callback": lambda update: self._download_progress(job, private, update), "cancellation_callback": lambda: not self._cooperate(job), "resume": True, "max_seconds": self.settings.max_long_source_seconds if job_content_format(job, private) == "long" else self.settings.max_source_seconds}
            parameters = inspect.signature(download_youtube).parameters
            if "progress_callback" not in parameters:
                kwargs = {}
            elif "max_seconds" not in parameters:
                kwargs.pop("max_seconds", None)
            if "write_thumbnail" in parameters:
                # Only a status-view poster; the job never reads it.
                kwargs["write_thumbnail"] = True
            try:
                source = download_youtube(private["url"], target_dir, self.settings, **kwargs)
            except DownloadStalled as stalled:
                # Keep the specific reason the media layer reported; the previous
                # blanket message told users "no byte progress" even when the
                # download never got past setup.
                self._download_progress(job, private, {"phase": "stalled", "message": redact(str(stalled)) or "The download stopped before it finished"})
                raise
            except MediaError:
                self._download_progress(job, private, {"phase": "failed", "message": "YouTube import failed; retry the import or check the source URL"})
                raise
            private["source_path"] = str(source)
            imported = youtube_import_metadata(source, consume=False)
            if imported:
                private["youtube_title"] = imported.get("title") or "YouTube source"
                if imported.get("creator"):
                    private["youtube_creator"] = imported["creator"]
            else:
                # Keep compatibility with older/test download adapters that
                # expose the title through the original helper only.
                private["youtube_title"] = youtube_import_title(source) or "YouTube source"
            if private.get("url"):
                project = self.db.get_project(job.project_id)
                creator = _youtube_creator_name(private.get("youtube_creator")) or (project.source_creator if project else None)
                title = str(private.get("youtube_title") or "").strip() or None
                if title == "YouTube source":
                    title = None
                if project and (project.source_creator != creator or (title and project.source_title != title) or (title and project.name_is_auto and project.name != " ".join(title.split())[:160].rstrip())):
                    project.source_creator = creator
                    if title:
                        project.source_title = title[:200]
                        if project.name_is_auto:
                            project.name = " ".join(title.split())[:160].rstrip() or project.name
                    project.updated_at = now_iso()
                    self.db.save_project(project)
            self._register_source(job, private, source)
            self._download_progress(job, private, {"phase": "complete", "downloaded_bytes": source.stat().st_size, "total_bytes": source.stat().st_size, "percent": 100, "message": "Download complete"})
            self.complete_step(job, "source", detail="YouTube source imported, validated, and added to library", private=private)
            private.pop("retry_import", None)
            self._save(job, private)
            _consume_youtube_sidecar(source)
            return source
        raise MediaError("The source file is missing from the mounted data directory")

    def _process_clip(self, job: Job, private: dict[str, Any]) -> None:
        rerender = private.get("caption_rerender")
        if isinstance(rerender, dict) and rerender.get("run_id"):
            self._process_caption_rerender(job, private, rerender)
            return
        if job_uses_fast_pipeline(job, private):
            self._process_clip_fast(job, private)
        else:
            self._process_clip_smart(job, private)


    def _music_voice_stem(self, job: Job, private: dict[str, Any], source: Path, metadata: dict[str, Any]) -> Path:
        if not metadata.get("audio"):
            raise MediaError("Keep voice, replace background music requires an audio track in the source video")
        from .voice_separation import MODEL_ID, SEPARATION_SETTINGS_ID, VoiceSeparationCancelled, separate_voice, validate_voice_stem

        source_hash = str(private.get("source_hash") or sha256_file(source))
        private["source_hash"] = source_hash
        target = self.settings.data_path / "jobs" / job.id / "transcription" / (
            f"voice-{source_hash[:24]}-{SEPARATION_SETTINGS_ID[:12]}.wav"
        )
        state = private.get("music_voice_stem")
        if isinstance(state, dict):
            path = Path(str(state.get("path") or ""))
            if (
                state.get("source_hash") == source_hash
                and state.get("model_identity") == MODEL_ID
                and state.get("settings_identity") == SEPARATION_SETTINGS_ID
                and path == target and path.is_file()
                and state.get("stem_hash") == sha256_file(path)
                and validate_voice_stem(path, float(metadata["duration"]), self.settings)
            ):
                return path

        target.parent.mkdir(parents=True, exist_ok=True)
        step = self._step_by_id(job, "audio") if job.steps else None
        step_live = step is not None and step.status in {"pending", "active"}
        if step_live:
            self.start_step(job, "audio", detail="Separating original narration from background music", label="Isolating original voice", progress=12, private=private)

        def cancelled() -> bool:
            return not self._cooperate(job)

        def progress(fraction: float) -> None:
            if step_live:
                percent = min(99, max(0, int(float(fraction) * 100)))
                self._apply_step(job, step, status="active", detail=f"Separating original voice ({percent}%)", current=percent, total=100)
                self._sync_legacy(job, step, label="Isolating original voice", progress=12 + percent * 0.15)
                self._save(job, private)

        try:
            result = separate_voice(
                source, target, self.settings, cancellation_callback=cancelled, progress_callback=progress,
                timeline_duration=float(metadata["duration"]),
            )
            if not result.is_file() or not validate_voice_stem(result, float(metadata["duration"]), self.settings):
                raise MediaError("Voice separation returned an empty or invalid narration stem")
            private["music_voice_stem"] = {
                "path": str(target), "source_hash": source_hash,
                "model_identity": MODEL_ID, "settings_identity": SEPARATION_SETTINGS_ID,
                "stem_hash": sha256_file(result),
            }
            self._save(job, private)
            return target
        except Exception as exc:
            if isinstance(exc, VoiceSeparationCancelled):
                raise media_module.TranscriptionCancelled("Voice separation cancelled") from exc
            if isinstance(exc, media_module.TranscriptionCancelled):
                raise
            if step_live:
                self.fail_step(job, "audio", detail=f"Voice isolation failed: {redact(str(exc)) or 'check the source and local separation model'}", private=private)
            if isinstance(exc, MediaError):
                raise
            raise MediaError(f"Could not isolate original narration: {redact(str(exc)) or 'check the source and local separation model'}") from exc

    def _process_caption_rerender(self, job: Job, private: dict[str, Any], request: dict[str, Any]) -> None:
        """Render a reviewed snapshot to a new immutable output before publishing it."""
        clip_id, revision, run_id = request.get("clip_id"), request.get("revision"), request.get("run_id")
        clip = next((item for item in job.clips if item.id == clip_id), None)
        override = (private.get("caption_overrides") or {}).get(clip_id)
        if not clip or not isinstance(override, dict) or override.get("revision") != revision:
            private["caption_rerender_error"] = "Caption revision is stale or unavailable"
            private.pop("caption_rerender", None)
            self._finish_caption_rerender(job, private, request)
            return
        from .captions import normalize_and_validate
        from .models import CaptionCue
        presentation_snapshot = private.get("presentation")
        presentation = presentation_snapshot.get("caption") if isinstance(presentation_snapshot, dict) and presentation_snapshot.get("version") in {1, 2} else None
        cues, issues = normalize_and_validate(
            list(override.get("cues") or []), clip.duration,
            aspect=str(private.get("aspect_ratio") or "9:16"),
            presentation=presentation if presentation in {"smart_speech_v1", "smart_speech_v2"} else None,
            style=job.style,
        )
        if any(issue["severity"] == "error" for issue in issues):
            private["caption_rerender_error"] = "Reviewed captions are invalid"
            private.pop("caption_rerender", None)
            self._finish_caption_rerender(job, private, request)
            return
        output_dir = self.settings.data_path / "jobs" / job.id / "clips"
        output = output_dir / f"{clip.index:02d}-caption-r{revision}.mp4"
        words = [{"text": cue["text"], "start": cue["start"], "end": cue["end"]} for cue in cues]
        try:
            source = self._source(job, private)
            metadata = probe_source(job, private, source, self.settings)
            music_track = self._music_track_source(job, private) if job.source_profile == "music" else None
            music_voice_track = (
                self._music_voice_stem(job, private, source, metadata)
                if job.source_profile == "music" and job.music_audio_mode.value == "replace_music_keep_voice"
                else None
            )
            if music_track is not None:
                speed = float(private.get("music_track_speed", 1.0))
                music_track = _media_fn("prepare_music_track")(
                    music_track, self.settings.data_path / "jobs" / job.id / "transcription" / f"music-{speed:.2f}.mp3",
                    speed, self.settings, duration=float(metadata["duration"]),
                    cancellation_callback=lambda: not self._cooperate(job),
                )
            if job.steps:
                self.start_step(job, "render", detail=f"Rendering caption revision {revision}", progress=40, private=private)
            overlays, provenance = self._video_overlay_for_clip(job, clip, private)
            render = _media_fn("render_clip" if overlays else "render_fast_clip")
            render_words = (
                [{"text": word["text"], "start": clip.start + float(word["start"]), "end": clip.start + float(word["end"])} for word in words]
                if overlays
                else words
            )
            if overlays:
                clip.provenance = [record for record in clip.provenance if record.provider != "personal-library"] + provenance
            music_presentation = private.get("music_presentation")
            music_treatments = private.get("music_treatments")
            music_kwargs = _music_render_kwargs(
                render,
                music_presentation.get("subtitle_theme", "clean") if isinstance(music_presentation, dict) else "clean",
                clip.music_top_text or private.get("music_top_text"),
                clip.music_treatment or (music_treatments.get(clip.id) if isinstance(music_treatments, dict) else None),
                music_presentation.get("lyric_animation") if isinstance(music_presentation, dict) else None,
                music_presentation.get("hook_text_format") if isinstance(music_presentation, dict) else None,
            ) if job.source_profile == "music" else {}
            rerender_kwargs = {
                "start": clip.start, "end": clip.end, "aspect": private["aspect_ratio"], "settings": self.settings,
                "has_audio": bool(metadata["audio"]), "words": render_words, "style": job.style,
                "hook_text": clip.hook_text,
                **({"visuals": [], "overlays": overlays} if overlays else {}),
                **_centered_partial_fill_kwargs(render, centered_partial_fill_eligible(job, private, metadata)),
                "subtitles_enabled": bool(private.get("burn_subtitles", job.burn_subtitles)),
                **_reaction_policy_render_kwargs(render, private, job.source_profile, bool(private.get("burn_subtitles", job.burn_subtitles))),
                "embed_subtitles": bool(private.get("embed_subtitles", job.embed_subtitles)),
                **_subscribe_render_kwargs(render, private.get("subscribe_animation")),
                **_format_render_kwargs(render, job_content_format(job, private)),
                **_creator_render_kwargs(render, youtube_creator_credit(job, private)),
                **_presentation_render_kwargs(render, private), **music_kwargs,
                **_editing_render_kwargs(render, private, job.source_profile),
                **({"music_track": music_track, "music_track_speed": 1.0} if music_track else {}),
                **({"music_voice_track": music_voice_track} if music_voice_track else {}),
                **({"music_audio_mode": job.music_audio_mode, "music_song_gain": job.music_song_gain, "music_original_audio_gain": job.music_original_audio_gain} if job.source_profile == "music" else {}),
            }
            render(source, output, **_compatible_render_kwargs(render, rerender_kwargs))
            # publish_clip_output reuses the stable asset identity in its transaction.
            job, clip, _ = self._publish_output(job, clip, output, private)
            clip.caption_cues = [CaptionCue.model_validate(cue) for cue in cues]
            job.clips = [clip if item.id == clip.id else item for item in job.clips]
            private["caption_rerender_applied_revision"] = revision
        except media_module.TranscriptionCancelled:
            raise
        except Exception as exc:
            output.unlink(missing_ok=True)
            for extension in ("ass", "srt", "vtt"):
                output.with_suffix(f".{extension}").unlink(missing_ok=True)
            private["caption_rerender_error"] = redact(str(exc))
        finally:
            if private.get("caption_rerender", {}).get("run_id") == run_id:
                private.pop("caption_rerender", None)
            self._finish_caption_rerender(job, private, request)

    def _finish_caption_rerender(self, job: Job, private: dict[str, Any], request: dict[str, Any]) -> None:
        """Finish revision work while retaining every previously published output."""
        if job.state == "cancelled_kept":
            self._save(job, private)
            return
        error = private.get("caption_rerender_error")
        if error:
            warning = f"Caption rerender failed; previous output retained: {error}"
            if warning not in job.warnings:
                job.warnings.append(warning)
        if job.steps:
            if error:
                self.fail_step(job, "render", detail=str(error), private=private)
            else:
                self.complete_step(job, "render", detail="Reviewed captions rendered and saved", private=private)
            self.complete_step(job, "verify", detail="Published outputs remain available", private=private)
        previous_state = request.get("previous_state")
        job.state = previous_state if previous_state in {"complete", "partial", "failed", "cancelled_kept"} else ("partial" if any(clip.state == "failed" for clip in job.clips) else "complete")
        job.stage = job.state
        job.stage_label = "Previous output retained; caption rerender failed" if error else "Reviewed captions ready"
        job.progress = 100
        job.error = request.get("previous_error")
        self._save(job, private)
        if job.steps:
            self.complete_step(job, "ready", detail=job.stage_label, private=private)

    def _transcribe_with_stages(self, job: Job, audio: Path, duration: float, private: dict[str, Any]) -> dict[str, Any]:
        profile = job.source_profile
        preserve_voice = profile == "music" and job.music_audio_mode.value == "replace_music_keep_voice"
        # The isolated narration is spoken audio: decode it with the speech
        # profile (speech model and VAD), not the sung-lyric profile.
        decode_profile = "speech" if preserve_voice else profile
        language = private.get("transcription_language", "en")
        # Keep the legacy speech call shape for injected/test adapters; the
        # music branch must explicitly consult its separate selected model.
        cached = media_module.is_whisper_model_cached(self.settings, profile=decode_profile) if decode_profile == "music" else media_module.is_whisper_model_cached(self.settings)
        model_label = "Preparing transcription model" if cached else "Downloading transcription model"
        self.start_step(job, "transcribe", detail=model_label, label=model_label, progress=16, private=private)
        started = time.monotonic()
        last_persist = started
        job.transcription_started_at = now_iso()
        job.transcription_total_seconds = duration
        job.transcription_activity = model_label
        self._save(job, private)

        def heartbeat() -> None:
            nonlocal last_persist
            now = time.monotonic()
            job.last_heartbeat_at = now_iso()
            job.transcription_elapsed_seconds = now - started
            if now - last_persist >= 1.0:
                self._save(job, private)
                last_persist = now

        callback = self._transcription_progress(job, private, duration)
        transcription_label = ("Transcribing isolated narration with speech VAD" if preserve_voice else "Transcribing music without speech VAD" if profile == "music" else "Transcribing audio")
        self.start_step(job, "transcribe", detail=transcription_label, label=transcription_label, progress=18, private=private)
        try:
            from .transcription import supervise
            if getattr(media_module.transcribe, "__module__", "engine.media") != "engine.media":
                # Test/injected adapters remain in-process so their barriers and
                # cancellation callbacks are observable; production Whisper is
                # always isolated by supervise().
                transcript = media_module.transcribe(
                    audio, self.settings, progress_callback=callback,
                    cancellation_callback=lambda: not self._cooperate(job), word_timestamps=True,
                    profile=decode_profile, language=language,
                )
            else:
                transcript = supervise(
                    audio, self.settings, progress=callback,
                    cancelled=lambda: not self._cooperate(job), heartbeat=heartbeat,
                    meaningful=lambda fraction: setattr(job, "transcription_processed_seconds", min(duration, duration * fraction)),
                    source_seconds=duration, profile=decode_profile, language=language,
                    vad_filter=True if preserve_voice else None,
                )
        finally:
            job.transcription_elapsed_seconds = time.monotonic() - started
            job.last_heartbeat_at = now_iso()
            self._save(job, private)
        self.start_step(job, "transcribe", detail="Finalising timed transcript", label="Finalising timed transcript", progress=32, private=private)
        return transcript

    def _transcription_progress(self, job: Job, private: dict[str, Any], duration: float):
        last_fraction = 0.0

        def report(fraction: float, _: str = "") -> None:
            nonlocal last_fraction
            fraction = max(0.0, min(1.0, float(fraction)))
            if fraction < 1 and fraction - last_fraction < 0.03:
                return
            last_fraction = fraction
            processed = min(duration, duration * fraction)
            label = (f"Transcribing isolated narration — {processed:.0f}s of {duration:.0f}s" if job.source_profile == "music" and job.music_audio_mode.value == "replace_music_keep_voice" else f"Transcribing music — {processed:.0f}s of {duration:.0f}s" if job.source_profile == "music" else f"Transcribing audio — {processed:.0f}s of {duration:.0f}s")
            step = self._step_by_id(job, "transcribe")
            self._apply_step(
                job, step, status="active", detail=label,
                current=int(processed), total=max(1, int(duration + .999)),
            )
            self._sync_legacy(job, step, label=label, progress=18 + 14 * fraction)
            job.transcription_processed_seconds = processed
            job.transcription_total_seconds = duration
            job.transcription_activity = label
            job.last_heartbeat_at = now_iso()
            self._save(job, private)

        return report

    def _local_planning_fallback(self, job: Job, private: dict[str, Any], pool: list[Candidate], error: Exception):
        warning = _openrouter_fallback_warning(error, job_provider_name(job))
        if warning not in job.warnings:
            job.warnings.append(warning)
        self.fail_step(job, "openrouter", detail=warning, private=private)
        self.start_step(job, "local_planning", detail="Using deterministic local planning fallback", label="Using local planning fallback", progress=33, private=private)
        chosen = pool[:int(private["count"])]
        self.complete_step(job, "local_planning", detail=f"{len(chosen)} candidates planned locally", private=private)
        return chosen

    def _plan_smart_candidates(self, job: Job, private: dict[str, Any], words: list[dict[str, Any]], *, local_only: bool = False):
        requested = int(private.get("effective_target", private["count"]))
        high_volume = private.get("batch_mode", job.batch_mode) == "high_volume"
        preserve_voice = job.source_profile == "music" and job.music_audio_mode.value == "replace_music_keep_voice"
        if high_volume and not preserve_voice:
            source_duration = float((private.get("source_metadata") or {}).get("duration", 0))
            pool = _high_volume_smart_candidates(words, job.style, requested, float(private["min_duration"]), float(private["max_duration"]), source_duration)
        else:
            pool = select_candidates(
                words, job.style, requested if preserve_voice else min(30, max(requested, requested * 3)),
                float(private["min_duration"]), float(private["max_duration"]),
                **({"strict_bounds": True} if preserve_voice else {}),
            )
        if local_only:
            self.start_step(job, "local_planning", detail="Planning isolated narration moments", label="Planning narration moments", progress=33, private=private)
            chosen = pool[:requested]
            self.complete_step(job, "local_planning", detail=f"{len(chosen)} narration moments planned locally", private=private)
            return chosen
        if not pool:
            return []
        if high_volume or not private.get("use_openrouter") or not job_allows_provider(job, private):
            self.start_step(job, "local_planning", detail="Using deterministic local planning", label="Planning clips locally", progress=33, private=private)
            chosen = pool[:requested]
            self.complete_step(job, "local_planning", detail=f"{len(chosen)} candidates planned locally", private=private)
            return chosen
        self.start_step(job, "openrouter", detail="Reviewing deterministic candidate excerpts", label=f"Planning clips with {job_provider_name(job)}", progress=33, private=private)
        excerpts = [
            {"index": index, "start": candidate.start, "end": candidate.end, "text": " ".join(str(word["text"]) for word in candidate.words)[:800]}
            for index, candidate in enumerate(pool)
        ]
        try:
            result = asyncio.run(self.profiles.openrouter_json(
                [{"role": "user", "content": f"Choose up to {requested} distinct candidate indexes for {job.style} short clips. Candidates: {json.dumps(excerpts, ensure_ascii=False)}"}],
                {
                    "type": "object",
                    "properties": {"indexes": {"type": "array", "items": {"type": "integer", "minimum": 0, "maximum": len(pool) - 1}, "minItems": 1, "maxItems": requested}},
                    "required": ["indexes"], "additionalProperties": False,
                },
                ollama=job_uses_ollama(job),
            ))
        except Exception as exc:
            # Only the optional provider call is guarded here. Cancellation and
            # process termination inherit BaseException and are never converted
            # into a local-planning fallback.
            return self._local_planning_fallback(job, private, pool, exc)
        indexes = result.get("indexes") if isinstance(result, dict) else None
        if not isinstance(indexes, list) or not indexes or len(indexes) > requested:
            return self._local_planning_fallback(job, private, pool, ValueError(f"{job_provider_name(job)} returned a malformed planning response"))
        indexes = [provider_json_index(index) for index in indexes]
        if any(index is None or not 0 <= index < len(pool) for index in indexes):
            return self._local_planning_fallback(job, private, pool, ValueError(f"{job_provider_name(job)} returned invalid candidate indexes"))
        unique = list(dict.fromkeys(indexes))
        if not unique:
            return self._local_planning_fallback(job, private, pool, ValueError(f"{job_provider_name(job)} returned no usable candidate indexes"))
        selected_indexes = set(unique)
        chosen = [pool[index] for index in unique[:requested]]
        # The provider is an ordering enhancement, not a reason to silently
        # reduce the requested output count when the validated local pool is
        # large enough. Fill any omitted slots in deterministic pool order.
        if len(chosen) < min(requested, len(pool)):
            chosen.extend(candidate for index, candidate in enumerate(pool) if index not in selected_indexes and len(chosen) < requested)
        self.complete_step(job, "openrouter", detail=f"AI planning completed for {len(chosen)} candidates", private=private)
        self.skip_step(job, "local_planning", detail=f"{job_provider_name(job)} planning succeeded", private=private)
        return chosen

    def _verify_music_boundaries(
        self, job: Job, private: dict[str, Any], planning_duration: float, *, allow_identical: bool = True,
    ) -> None:
        self.start_step(job, "boundaries", detail="Verifying music clip windows", label="Verifying music boundaries", progress=36, private=private)
        try:
            _validate_music_windows(
                job.clips, planning_duration,
                float(private["min_duration"]), float(private["max_duration"]),
                allow_identical=allow_identical,
            )
        except MediaError as exc:
            self.fail_step(job, "boundaries", detail=str(exc), private=private)
            raise
        distinct = len({(float(item.start), float(item.end)) for item in job.clips})
        self.complete_step(job, "boundaries", detail=f"{distinct} music boundaries verified", private=private)

    def _repair_saved_music_plan(self, job: Job, private: dict[str, Any], words: list[dict[str, Any]], planning_duration: float) -> None:
        """Reconcile a saved 'Keep voice, replace background music' plan.

        Completed clips keep their ids, outputs, Library links and blobs.
        Invalid unpublished windows are regenerated deterministically from the
        cached narration transcript without re-downloading or re-separating;
        regenerated windows never overlap retained windows.  A partial plan
        that cannot be safely regenerated keeps its completed outputs and
        fails with an actionable error instead of publishing invalid windows.
        """
        minimum = float(private["min_duration"])
        maximum = float(private["max_duration"])
        completed = [clip for clip in job.clips if clip.state == "complete"]
        for clip in completed:
            start, end = float(clip.start), float(clip.end)
            if not math.isfinite(start) or not math.isfinite(end) or not math.isfinite(end - start):
                raise MediaError(
                    f"Completed clip {clip.index} has a non-finite saved boundary; its published output was kept. "
                    "Repair the project from a valid checkpoint before continuing."
                )
        completed_windows = [(float(clip.start), float(clip.end)) for clip in completed]
        if len(completed_windows) != len(set(completed_windows)):
            raise MediaError(
                "Completed Keep voice clips repeat the same narration window; published outputs were kept. "
                "Remove or regenerate the duplicate clip before continuing."
            )
        retained = sorted(set(completed_windows))

        def overlaps(left: tuple[float, float], right: tuple[float, float]) -> bool:
            return max(0.0, min(left[1], right[1]) - max(left[0], right[0])) > 1e-6

        def window_is_usable(clip: Clip) -> bool:
            start, end = float(clip.start), float(clip.end)
            duration = end - start
            if not math.isfinite(start) or not math.isfinite(end) or not math.isfinite(duration):
                return False
            if start < -1e-6 or end > planning_duration + 1e-6:
                return False
            if duration < minimum - 1e-6 or duration > maximum + 1e-6:
                return False
            return not any(overlaps((float(clip.start), float(clip.end)), window) for window in retained)

        kept: list[Clip] = []
        discarded: list[Clip] = []
        for clip in sorted(
            (item for item in job.clips if item.state != "complete"),
            key=lambda item: (
                float(item.start) if math.isfinite(float(item.start)) else math.inf,
                float(item.end) if math.isfinite(float(item.end)) else math.inf,
                item.index,
            ),
        ):
            if window_is_usable(clip) and not any(overlaps((float(clip.start), float(clip.end)), (float(item.start), float(item.end))) for item in kept):
                kept.append(clip)
            else:
                discarded.append(clip)
        if not discarded:
            return
        if not completed:
            # Nothing has been published, so the whole invalid plan is an
            # unpublished checkpoint.  Re-plan below through the ordinary
            # planning path and only reset derived state tied to the
            # discarded clips; source, stem and transcript caches stay valid.
            warning = "A saved plan violated the requested narration bounds; queued clips were regenerated from the cached transcript."
            if warning not in job.warnings:
                job.warnings.append(warning)
            job.clips = []
            job.total_items = 0
            job.planned_count = 0
            self._save(job, private)
            return
        slots = list(discarded)
        reserve = retained + [(float(item.start), float(item.end)) for item in kept]
        requested = int(private.get("effective_target", private["count"]))
        reserved_count = len(reserve)
        candidates = select_candidates(
            words, job.style, requested + reserved_count, minimum, maximum,
            strict_bounds=True, reserved_windows=tuple(reserve),
        )[:len(slots)]
        if len(candidates) < len(slots):
            raise MediaError(
                f"Only {reserved_count + len(candidates)} of {requested} narration windows fit without overlapping "
                f"{len(completed)} completed clip(s); {len(completed)} completed output(s) were kept. "
                "Choose fewer clips to finish this project safely."
            )
        rebuilt: list[Clip] = []
        for slot, candidate in zip(slots, candidates):
            clip = clip_from_candidate(candidate, slot.index)
            clip.id = str(uuid.uuid4())
            clip.music_track = job.music_track
            clip.music_audio_mode = job.music_audio_mode
            clip.music_song_gain = job.music_song_gain
            clip.music_original_audio_gain = job.music_original_audio_gain
            excerpt = " ".join(str(word["text"]) for word in candidate.words)
            clip.visual_label = visual_concept(excerpt)
            clip.fallback_used = False
            rebuilt.append(clip)
        discarded_ids = {id(item) for item in discarded}
        job.clips = sorted(
            [item for item in job.clips if item.state == "complete" or id(item) not in discarded_ids] + rebuilt,
            key=lambda item: (float(item.start), float(item.end), item.index),
        )
        job.total_items = len(job.clips)
        job.planned_count = len(job.clips)
        warning = f"{len(rebuilt)} queued clip(s) violated the requested narration bounds and were regenerated from the cached transcript; completed outputs were kept."
        if warning not in job.warnings:
            job.warnings.append(warning)
        self._save(job, private)

    @staticmethod
    def _hook_transcript_excerpt(words: list[dict[str, Any]], start: float, end: float) -> str:
        excerpt = []
        for word in words:
            try:
                word_start = float(word.get("start", -1))
            except (TypeError, ValueError):
                continue
            if start <= word_start < end:
                excerpt.append(str(word.get("text", "")))
        return " ".join(excerpt)

    def _generate_hook_text(self, job: Job, private: dict[str, Any], words: list[dict[str, Any]]) -> None:
        step = next((item for item in job.steps if item.id == "hook_text"), None)
        if not job.hook_text_enabled or not step:
            return
        state = private.get("hook_text")
        state = state if isinstance(state, dict) else {"enabled": True, "status": "pending"}
        if state.get("status") in {"complete", "failed"}:
            return
        if job.content_format != "short" or job.source_profile != "speech" or job.processing_mode != "smart" or job.batch_mode != "standard":
            self.fail_step(job, "hook_text", detail="AI hook text is not eligible for this job", private=private)
            return
        planning_step = next((item for item in job.steps if item.id == "openrouter"), None)
        interrupted = state.get("status") == "generating"
        self.start_step(job, "hook_text", detail="Writing transcript-grounded hooks", label="Writing hook text", progress=38, private=private)
        private["hook_text"] = {"enabled": True, "status": "generating"}
        manual_text = state.get("manual_text")
        if isinstance(manual_text, str) and manual_text.strip():
            text = manual_text.strip()
            for clip in job.clips:
                clip.hook_text = text
            private["hook_text"] = {"enabled": True, "status": "complete", "provider": "manual", "manual_text": text}
            self.complete_step(job, "hook_text", detail=f"Custom text applied to {len(job.clips)} clips", private=private)
            return
        if not job_allows_provider(job, private) or not private.get("use_openrouter", True) or interrupted or (planning_step and planning_step.status == "failed"):
            for clip in job.clips:
                excerpt = self._hook_transcript_excerpt(words, clip.start, clip.end)
                clip.hook_text = local_hook_text(excerpt)
            private["hook_text"] = {"enabled": True, "status": "complete" if any(clip.hook_text for clip in job.clips) else "failed", "provider": "local"}
            if not any(clip.hook_text for clip in job.clips):
                job.warnings.append("Local hook text unavailable: transcript excerpts were too short or unsuitable.")
                self.fail_step(job, "hook_text", detail="No suitable transcript text for local hooks", private=private)
            else:
                self.complete_step(job, "hook_text", detail=f"{sum(bool(clip.hook_text) for clip in job.clips)} of {len(job.clips)} clips · local", private=private)
            return
        self._save(job, private)
        project = self.db.get_project(job.project_id)
        title = (project.name if project else None) or str(private.get("source_name") or "")
        excerpts = []
        for clip in job.clips:
            excerpt = self._hook_transcript_excerpt(words, clip.start, clip.end)
            excerpts.append({
                "index": clip.index,
                "style": job.style.title(),
                "duration": clip.duration,
                "transcript_excerpt": excerpt[:800],
                "title": title,
            })
        reason = None
        invalid_items = False
        try:
            result = asyncio.run(self.profiles.openrouter_json(
                [{"role": "system", "content": HOOK_TEXT_RULES}, {"role": "user", "content": hook_text_clips(excerpts)}],
                hook_text_schema(len(excerpts)), temperature=0.8, ollama=job_uses_ollama(job),
            ))
            hooks = result.get("hooks") if isinstance(result, dict) else None
            if not isinstance(hooks, list):
                raise ValueError("provider returned malformed JSON")
            values: dict[int, str] = {}
            seen: set[int] = set()
            valid_indexes = {clip.index for clip in job.clips}
            for item in hooks:
                index = provider_json_index(item.get("index")) if isinstance(item, dict) else None
                if index is None or index not in valid_indexes or index in seen:
                    invalid_items = True
                    continue
                seen.add(index)
                normalized = normalize_hook_text(item.get("text"))
                if normalized is None:
                    invalid_items = True
                    continue
                values[index] = normalized
            if seen != valid_indexes:
                invalid_items = True
            for clip in job.clips:
                clip.hook_text = values.get(clip.index)
            available = len(values)
            if available == 0:
                reason = "provider returned no valid hook text"
            elif invalid_items:
                reason = "some hook items were missing or invalid"
        except Exception as exc:
            reason = " ".join(redact(provider_runtime_message(exc, job_provider_name(job))).split()).strip(" .") or "provider request failed"
            for clip in job.clips:
                clip.hook_text = None
        local_count = 0
        if reason:
            for clip in job.clips:
                if not clip.hook_text:
                    excerpt = self._hook_transcript_excerpt(words, clip.start, clip.end)
                    clip.hook_text = local_hook_text(excerpt)
                    local_count += int(bool(clip.hook_text))
        if reason:
            warning = f"AI hook text unavailable: {reason}. Local transcript hooks supplied for {local_count} clips."
            if warning not in job.warnings:
                job.warnings.append(warning)
            private["hook_text"] = {"enabled": True, "status": "failed" if not any(clip.hook_text for clip in job.clips) else "complete", "reason": reason, "local_fallback_count": local_count}
            if any(clip.hook_text for clip in job.clips):
                self.complete_step(job, "hook_text", detail=f"{sum(bool(clip.hook_text) for clip in job.clips)} of {len(job.clips)} clips; local fallback for {local_count}", private=private)
            else:
                self.fail_step(job, "hook_text", detail=warning, private=private)
        else:
            private["hook_text"] = {"enabled": True, "status": "complete"}
            self.complete_step(job, "hook_text", detail=f"{len(job.clips)} of {len(job.clips)} clips", private=private)
        self._save(job, private)

    def _generate_youtube_metadata(self, job: Job, private: dict[str, Any], words: list[dict[str, Any]]) -> None:
        """Generate cheap, transcript-grounded metadata before atomic clip publication."""
        if not job.youtube_metadata_enabled or job.processing_mode == "fast":
            return
        if job.content_format != "short" or job.source_profile not in {"speech", "music"} or not words:
            for clip in job.clips:
                if clip.state != "complete":
                    clip.youtube_metadata_status = "unavailable"
                    clip.youtube_metadata_reason = "Suitable saved transcript content is unavailable."
            self._save(job, private)
            return
        config = private.get("youtube_metadata")
        config = config if isinstance(config, dict) else {}
        model_id = str(config.get("model_id") or job.youtube_metadata_model_id or "google/gemini-2.5-flash-lite")
        language = str((private.get("transcript") or {}).get("language") or private.get("transcription_language") or "the transcript language")
        project = self.db.get_project(job.project_id)
        source_title = source_context_title(project, private)
        channel = str((project.source_creator if project else None) or private.get("youtube_creator") or "")[:120]
        excerpts: dict[str, str] = {}
        for clip in job.clips:
            text = " ".join(
                str(word.get("text", "")).strip()
                for word in words
                if isinstance(word, dict)
                and isinstance(word.get("start"), (int, float))
                and isinstance(word.get("end"), (int, float))
                and clip.start <= float(word["start"]) < clip.end
                and clip.start < float(word["end"]) <= clip.end
                and str(word.get("text", "")).strip()
            )
            excerpts[clip.id] = text[:1600]

        state = private.setdefault("youtube_metadata_generation", {})
        if not isinstance(state, dict):
            state = private["youtube_metadata_generation"] = {}
        cache = private.setdefault("youtube_metadata_cache", {})
        if not isinstance(cache, dict):
            cache = private["youtube_metadata_cache"] = {}
        pending: list[tuple[Clip, str, str]] = []
        for clip in job.clips:
            if clip.state == "complete" or clip.title and clip.youtube_metadata_status == "generated":
                continue
            excerpt = excerpts.get(clip.id, "")
            if len(excerpt.strip()) < 20:
                clip.youtube_metadata_status = "unavailable"
                clip.youtube_metadata_reason = "The clip has insufficient transcript context; no metadata was invented."
                continue
            cache_key = hashlib.sha256(json.dumps({
                "range": [round(clip.start, 3), round(clip.end, 3)], "text": excerpt,
                "language": language, "model": model_id, "prompt": SEO_PROMPT_VERSION,
            }, ensure_ascii=False, sort_keys=True).encode()).hexdigest()
            cached = cache.get(cache_key)
            if isinstance(cached, dict) and isinstance(cached.get("title"), str) and isinstance(cached.get("description"), str):
                clip.title = cached["title"]
                clip.title_source = "ai"
                clip.youtube_description = cached["description"]
                clip.youtube_metadata_status = "generated"
                clip.youtube_metadata_model = model_id
                clip.youtube_metadata_generated_at = cached.get("generated_at")
                clip.youtube_metadata_cost_usd = cached.get("cost_usd")
                clip.youtube_metadata_cost_kind = cached.get("cost_kind", "estimated")
                clip.youtube_metadata_revision += 1
                state[clip.id] = {"status": "generated", "cache_key": cache_key, "updated_at": time.time()}
                continue
            current = state.get(clip.id)
            if isinstance(current, dict) and current.get("status") == "in_flight":
                # A crash/timeout is ambiguous. Never replay a paid request blindly.
                clip.youtube_metadata_status = "unavailable"
                clip.youtube_metadata_reason = "A previous generation attempt was interrupted; explicitly retry to try again."
                state[clip.id] = {"status": "unavailable", "reason": clip.youtube_metadata_reason, "cache_key": cache_key, "updated_at": time.time()}
                continue
            pending.append((clip, excerpt, cache_key))

        # Retried renders/restarts reuse successful results already stored in the
        # job payload; completed clips are not sent again.
        # Fail closed on corrupt call/spend counters before saving or calling providers.
        private["youtube_metadata_generation_calls"] = self.db._normalize_metadata_calls(private.get("youtube_metadata_generation_calls", 0))
        private["youtube_metadata_spend_estimate_usd"] = self.db._normalize_metadata_spend(private.get("youtube_metadata_spend_estimate_usd", 0.0))
        self._save(job, private)
        if not pending:
            return
        if not job_allows_provider(job, private) or not private.get("provider_available", True):
            state = private.setdefault("youtube_metadata_generation", {})
            for clip, excerpt, cache_key in pending:
                clip.youtube_description = normalize_seo_description(excerpt)
                clip.youtube_metadata_status = "fallback" if clip.youtube_description else "unavailable"
                clip.youtube_metadata_reason = "Transcript based local metadata"
                state[clip.id] = {"status": clip.youtube_metadata_status, "cache_key": cache_key, "provider": "local", "updated_at": time.time()}
            self._save(job, private)
            return
        if private["youtube_metadata_generation_calls"] >= 5:
            self._metadata_generation_fallback(job, private, pending, "The five-request per-job metadata limit was reached.")
            return
        if private["youtube_metadata_spend_estimate_usd"] >= 0.05:
            self._metadata_generation_fallback(job, private, pending, "The conservative $0.05 estimated metadata budget for this job is exhausted.")
            return

        try:
            models = asyncio.run(self.profiles.openrouter_models(ollama=job_uses_ollama(job)))
            selected = next((item for item in models if item.id == model_id), None)
            if not selected or not selected.pricing:
                raise ProviderError("unavailable", ollama_model_missing(model_id) if job_uses_ollama(job) else "The selected metadata model is unavailable or has unknown pricing.")
            try:
                input_rate = float(selected.pricing["prompt"]) * 1_000_000
                output_rate = float(selected.pricing["completion"]) * 1_000_000
            except (KeyError, TypeError, ValueError):
                raise ProviderError("unavailable", "The selected metadata model has unknown pricing.") from None
            if not math.isfinite(input_rate) or not math.isfinite(output_rate) or input_rate > 0.10 or output_rate > 0.40:
                raise ProviderError("unavailable", "The selected metadata model exceeds the $0.10/$0.40 per-million-token safety limit.")
            if "response_format" not in selected.supported_parameters:
                raise ProviderError("unavailable", "The selected metadata model does not advertise structured JSON output support.")
        except Exception as exc:
            self._metadata_generation_fallback(job, private, pending, provider_runtime_message(exc, job_provider_name(job)))
            return

        prompt_version = SEO_PROMPT_VERSION
        schema = {
            "type": "object", "additionalProperties": False,
            "properties": {"clips": {"type": "array", "minItems": 1, "maxItems": 10, "items": {
                "type": "object", "additionalProperties": False,
                "properties": {"clip_id": {"type": "string"}, "title": {"type": "string", "minLength": 1, "maxLength": 100}, "description": {"type": "string", "maxLength": 500}},
                "required": ["clip_id", "title", "description"],
            }}}, "required": ["clips"],
        }
        calls = int(private["youtube_metadata_generation_calls"])
        spent = float(private["youtube_metadata_spend_estimate_usd"])
        title_set = {str(clip.title).casefold() for clip in job.clips if clip.title}
        # Titles must be unique across the whole Library, not only this job.
        avoid_titles = sorted({asset.title for asset in self.db.list_assets(origin="generated-clip") if asset.source_job_id != job.id})[:200]
        title_set.update(title.casefold() for title in avoid_titles)
        failed_reason = None
        # Up to eight clips per request; each needs roughly 180 output tokens
        # for its ID, title and 120–300 character description. Smaller
        # advertised contexts reduce the batch rather than truncating IDs.
        batch_size = max(1, min(8, ((selected.context_length or 4096) - 1600) // 700))
        for offset in range(0, len(pending), batch_size):
            batch = pending[offset:offset + batch_size]
            if calls >= 5:
                failed_reason = "The five-request per-job metadata limit was reached."
                break
            excerpts_payload = [{"clip_id": clip.id, "start_seconds": round(clip.start, 2), "end_seconds": round(clip.end, 2), "transcript": excerpt} for clip, excerpt, _ in batch]
            system = SEO_TITLE_RULES
            user = json.dumps({"output_format": job.content_format, "transcript_language": language, "source_title": source_title, "channel_name": channel, "user_topic": str(private.get("topic") or "")[:200], "avoid_titles": avoid_titles, "clips": excerpts_payload}, ensure_ascii=False)
            estimated_input = max(1, (len(system) + len(user) + 3) // 4)
            estimated_output = 120 + 180 * len(batch)
            estimated_cost = 2 * (estimated_input * 0.10 + estimated_output * 0.40) / 1_000_000
            if spent + estimated_cost > 0.05:
                failed_reason = "The conservative $0.05 estimated metadata budget for this job is exhausted."
                break
            for clip, _, cache_key in batch:
                started_at = time.time()
                state[clip.id] = {"status": "in_flight", "cache_key": cache_key, "model": model_id, "prompt_version": prompt_version, "started_at": started_at, "updated_at": started_at}
                clip.youtube_metadata_status = "pending"
                clip.youtube_metadata_model = model_id
            # Durable reservation before network I/O; ambiguous work is not replayed.
            calls += 1
            spent += estimated_cost
            private["youtube_metadata_generation_calls"] = calls
            private["youtube_metadata_spend_estimate_usd"] = spent
            self._save(job, private)
            try:
                result = asyncio.run(self.profiles.openrouter_json(
                    [{"role": "system", "content": system}, {"role": "user", "content": user}], schema,
                    require_saved_profile=True, model_id=model_id, temperature=0.4, max_tokens=estimated_output,
                    provider={"require_parameters": True, "max_price": {"prompt": 0.10, "completion": 0.40}},
                    reasoning={"enabled": False}, include_usage=True, ollama=job_uses_ollama(job),
                ))
                if not result or not isinstance(result, tuple):
                    raise ProviderError("not_configured", "Connect and test the selected OpenRouter profile before generating metadata.")
                payload, usage = result
                returned = payload.get("clips")
                if not isinstance(returned, list):
                    raise ValueError("Provider returned malformed structured output")
                wanted = {clip.id for clip, _, _ in batch}
                seen: set[str] = set()
                valid: dict[str, YouTubeMetadataUpdate] = {}
                for item in returned:
                    if not isinstance(item, dict) or not isinstance(item.get("clip_id"), str) or item["clip_id"] not in wanted or item["clip_id"] in seen:
                        raise ValueError("Provider returned duplicate or unknown clip identifiers")
                    seen.add(item["clip_id"])
                    clip = next(entry[0] for entry in batch if entry[0].id == item["clip_id"])
                    # One weak or repeated title keeps that clip's rule-based
                    # title; it no longer discards the rest of the batch.
                    title = normalize_seo_title(item.get("title"))
                    if not title or title.casefold() in title_set:
                        failed_reason = failed_reason or "The provider returned a repeated or unusable title for some clips"
                        continue
                    try:
                        metadata = YouTubeMetadataUpdate(revision=clip.youtube_metadata_revision, title=title, description=normalize_seo_description(item.get("description")))
                    except ValueError:
                        failed_reason = failed_reason or "The provider returned an unusable title for some clips"
                        continue
                    title_set.add(title.casefold())
                    valid[clip.id] = metadata
                if seen != wanted:
                    failed_reason = failed_reason or "The provider omitted some clips"
                now = now_iso()
                prompt_tokens = usage.get("prompt_tokens") if isinstance(usage.get("prompt_tokens"), int) else estimated_input
                completion_tokens = usage.get("completion_tokens") if isinstance(usage.get("completion_tokens"), int) else estimated_output
                actual_cost = usage.get("cost")
                if not isinstance(actual_cost, (int, float)) or actual_cost < 0:
                    actual_cost = (prompt_tokens * input_rate + completion_tokens * output_rate) / 1_000_000
                for clip, _, cache_key in batch:
                    value = valid.get(clip.id)
                    if value is None:
                        continue
                    clip.title = value.title
                    clip.title_source = "ai"
                    clip.youtube_description = value.description
                    clip.youtube_metadata_status = "generated"
                    clip.youtube_metadata_reason = None
                    clip.youtube_metadata_model = model_id
                    clip.youtube_metadata_generated_at = now
                    clip.youtube_metadata_input_tokens = max(0, prompt_tokens // len(batch))
                    clip.youtube_metadata_output_tokens = max(0, completion_tokens // len(batch))
                    clip.youtube_metadata_cost_usd = float(actual_cost) / len(batch)
                    clip.youtube_metadata_cost_kind = "actual" if usage.get("cost") is not None else "estimated"
                    clip.youtube_metadata_revision += 1
                    cache[cache_key] = {"title": value.title, "description": value.description, "generated_at": now, "cost_usd": float(actual_cost) / len(batch), "cost_kind": clip.youtube_metadata_cost_kind, "model": model_id}
                    state[clip.id] = {"status": "generated", "cache_key": cache_key, "model": model_id, "updated_at": time.time()}
                self._save(job, private)
            except Exception as exc:
                failed_reason = " ".join(redact(provider_runtime_message(exc, job_provider_name(job))).split()).strip(" .") or "Provider request failed"
                break
        remaining = [entry for entry in pending if entry[0].youtube_metadata_status != "generated"]
        if remaining:
            self._metadata_generation_fallback(job, private, remaining, failed_reason or "Metadata generation was unavailable.")

    def _metadata_generation_fallback(self, job: Job, private: dict[str, Any], pending: list[tuple[Clip, str, str]], reason: str) -> None:
        for clip, excerpt, cache_key in pending:
            sentence = " ".join(excerpt.split()).strip()[:500]
            clip.youtube_description = sentence if len(sentence) >= 40 else ""
            clip.youtube_metadata_status = "fallback" if clip.youtube_description else "unavailable"
            clip.youtube_metadata_reason = reason[:300]
            state = private.setdefault("youtube_metadata_generation", {})
            if isinstance(state, dict):
                state[clip.id] = {"status": clip.youtube_metadata_status, "cache_key": cache_key, "reason": reason[:300], "updated_at": time.time()}
        warning = f"YouTube metadata unavailable: {reason}. Clips remain playable with deterministic titles."
        if warning not in job.warnings:
            job.warnings.append(warning)
        self._save(job, private)

    def _snapshot_video_overlays(self, job: Job, private: dict[str, Any], words: list[dict[str, Any]]) -> dict[str, Any]:
        """Freeze each selected asset before the first render can publish a clip."""
        saved = private.get("library_overlay_snapshot")
        if isinstance(saved, dict) and isinstance(saved.get("clips"), dict):
            return saved["clips"]
        snapshot: dict[str, Any] = {}
        enabled = bool(job.library_overlays_enabled and private.get("library_overlays_enabled", False))
        if enabled:
            source_blob_id = job.source_blob_id or str(private.get("source_hash") or "")
            for clip in job.clips:
                excerpt = " ".join(
                    str(word.get("text", "")) for word in words
                    if float(word.get("end", 0)) > clip.start and float(word.get("start", 0)) < clip.end
                )
                visual = self.rules.resolve_video_overlay(
                    excerpt, exclude_project_id=job.project_id, exclude_job_id=job.id,
                    exclude_blob_id=source_blob_id,
                )
                asset = visual.asset
                if asset and visual.asset_path and visual.asset_path.is_file():
                    snapshot[clip.id] = {
                        "asset_id": asset.id, "blob_id": asset.blob_id,
                        "content_hash": asset.content_hash, "title": asset.title,
                        "licence": asset.licence, "attribution": asset.attribution or asset.title,
                        "query": excerpt, "match_reason": visual.match_reason,
                    }
                else:
                    snapshot[clip.id] = None
        private["library_overlay_snapshot"] = {"version": 1, "clips": snapshot}
        self._save(job, private)
        return snapshot

    def _video_overlay_for_clip(self, job: Job, clip: Clip, private: dict[str, Any]) -> tuple[list[tuple[Path, float, float]], list[ProvenanceRecord]]:
        """Load only the asset identity chosen in the persisted job snapshot."""
        entry = (private.get("library_overlay_snapshot") or {}).get("clips", {}).get(clip.id)
        if not isinstance(entry, dict) or not job.library_overlays_enabled:
            return [], []
        relative = self.db.blob_relative_path(str(entry.get("blob_id") or ""))
        if not relative:
            return [], []
        try:
            path = confined(self.settings.data_path, *relative.split("/"))
        except ValueError:
            return [], []
        if not path.is_file() or path.suffix.casefold() not in (IMAGE_SUFFIXES | ALLOWED_VIDEO_SUFFIXES):
            return [], []
        duration = float(clip.duration)
        if duration <= 1:
            return [], []
        provenance = ProvenanceRecord(
            id=str(uuid.uuid4()), provider="personal-library", licence=str(entry.get("licence") or "User supplied"),
            attribution=str(entry.get("attribution") or entry.get("title") or "Library asset"),
            query=str(entry.get("query") or ""), match_reason=str(entry.get("match_reason") or "Explicitly eligible Library asset"),
            content_hash=entry.get("content_hash"),
        )
        return [(path, .65, min(3.4, duration - .2))], [provenance]

    def create_source_only_rerender(self, job: Job, clip_ids: list[str]) -> Job:
        """Queue an immutable new job using the saved source and selected clip ranges."""
        if job.mode != "clip":
            raise ValueError("Source-only regeneration is available for Clip jobs")
        if job.state not in {"complete", "partial", "failed", "cancelled_kept"}:
            raise ValueError("Wait for the current job to finish before regenerating outputs")
        private = self.db.get_job_private(job.id)
        if private.get("caption_rerender"):
            raise ValueError("Wait for caption editing to finish before regenerating outputs")
        source_value = private.get("source_path")
        source = Path(str(source_value)) if source_value else None
        if source is None or not source.is_file():
            project = self.db.get_project(job.project_id)
            source_blob_id = job.source_blob_id or (project.source_blob_id if project else None)
            relative = self.db.blob_relative_path(source_blob_id) if source_blob_id else None
            if relative:
                source = confined(self.settings.data_path, *relative.split("/"))
        if source is None or not source.is_file() or source.is_symlink():
            raise ValueError("The original source is no longer available for regeneration")
        requested = list(dict.fromkeys(clip_ids))
        if not requested:
            raise ValueError("Select at least one completed clip")
        by_id = {clip.id: clip for clip in job.clips}
        if any(clip_id not in by_id for clip_id in requested):
            raise KeyError(next(clip_id for clip_id in requested if clip_id not in by_id))
        originals = [by_id[clip_id] for clip_id in requested]
        if any(clip.state != "complete" for clip in originals):
            raise ValueError("Only completed clips can be regenerated")
        new_id = str(uuid.uuid4())
        clips = [clip.model_copy(deep=True, update={
            "id": str(uuid.uuid4()), "state": "queued", "selected": True, "error": None,
            "output_name": None, "blob_id": None, "library_asset_id": None,
            "width": None, "height": None, "folder_id": None, "published_at": None,
            "preview_url": None, "thumbnail_url": None, "download_url": None,
            "provenance": [], "fallback_used": False,
        }) for clip in originals]
        old_caption_overrides = private.get("caption_overrides")
        regenerated_caption_overrides: dict[str, Any] = {}
        if isinstance(old_caption_overrides, dict):
            for original, regenerated_clip in zip(originals, clips):
                override = old_caption_overrides.get(original.id)
                if isinstance(override, dict) and override.get("revision") == original.caption_revision:
                    regenerated_caption_overrides[regenerated_clip.id] = dict(override)
        new_private = dict(private)
        new_private["caption_overrides"] = regenerated_caption_overrides
        new_private["source_only_regeneration"] = True
        new_private["source_path"] = str(source)
        new_private["library_overlays_enabled"] = False
        new_private["processing_mode"] = job.processing_mode
        new_private["execution_policy"] = "engine_only"
        new_private["use_openrouter"] = False
        new_private["youtube_metadata"] = {"enabled": False, "status": "disabled"}
        new_private["hook_text"] = {"enabled": False, "status": "disabled"}
        new_private.pop("library_overlay_snapshot", None)
        new_private.pop("caption_rerender", None)
        new_private.pop("caption_rerender_error", None)
        fast = job_uses_fast_pipeline(job, new_private)
        steps = self._fast_steps() if fast else self._smart_steps(False, job.source_profile, include_hook_text=False, preserve_voice=job.music_audio_mode.value == "replace_music_keep_voice")
        warnings = ["New source-only versions are rendering from the saved original source. Previous outputs are preserved."]
        if job.source_profile == "music":
            repeated = len(clips) - len({(clip.start, clip.end) for clip in clips})
            if repeated:
                warnings.append(f"This regeneration repeats {repeated} selected Music clip(s) because their lyric windows were duplicated.")
        new_job = job.model_copy(deep=True, update={
            "id": new_id, "source_blob_id": job.source_blob_id or (self.db.get_project(job.project_id).source_blob_id if self.db.get_project(job.project_id) else None), "state": "queued",
            "stage": "queued", "stage_label": "Source-only regeneration queued", "progress": 0,
            "current_item": 0, "total_items": len(clips), "planned_count": len(clips),
            "successful_count": 0, "execution_policy": "engine_only", "library_overlays_enabled": False,
            "hook_text_enabled": False, "youtube_metadata_enabled": False,
            "clips": clips, "steps": steps, "error": None, "warnings": warnings,
        })
        self.db.save_job(new_job, new_private)
        project = self.db.get_project(job.project_id)
        if project:
            project.latest_job_id = new_id
            project.state = "queued"
            project.updated_at = now_iso()
            self.db.save_project(project)
        return new_job

    def _process_clip_smart(self, job: Job, private: dict[str, Any]) -> None:
        source = self._source(job, private)
        if not self._cooperate(job):
            self._save(job)
            return
        metadata = _saved_source_metadata(private)
        if metadata is None:
            self.start_step(job, "probe", detail="Running FFprobe validation", label="Validating source with FFprobe", progress=8, private=private)
            metadata = probe_source(job, private, source, self.settings)
            private["source_metadata"] = metadata
            self.complete_step(job, "probe", detail=_probe_detail(metadata), private=private)
        for warning in _source_quality_warnings(metadata):
            if warning not in job.warnings:
                job.warnings.append(warning)
        profile = job.source_profile
        music_track = self._music_track_source(job, private) if profile == "music" else None
        preserve_voice = profile == "music" and job.music_audio_mode.value == "replace_music_keep_voice"
        music_voice_track = self._music_voice_stem(job, private, source, metadata) if preserve_voice else None
        if not metadata["audio"] and music_track is None:
            requirement = "readable sung vocals" if job.source_profile == "music" else "speech"
            raise MediaError(f"This video has no readable audio track. Automatic clips require {requirement}; retain it as a source for manual editing.")
        if job.source_profile == "music" and job.music_audio_mode.value == "mix_original" and music_track is not None and not metadata["audio"]:
            warning = f"Original audio was unavailable; the background song was rendered at {job.music_song_gain * 100:g}% volume."
            if warning not in job.warnings:
                job.warnings.append(warning)
        source_duration = float(metadata["duration"])
        # Keep the selected source separate from the render-ready copy. Music
        # ASR can now cache/check the original identity before doing any audio
        # conversion, and produce decoder PCM without an intermediate MP3.
        music_track_source = music_track
        transcript_source = music_voice_track or source
        # A selected song often continues past the visual source boundary. Keep
        # bounded real audio after that boundary so Whisper can finish its last
        # phrase; clip selection/rendering remain limited to the video duration.
        transcript_duration = (
            source_duration if preserve_voice else
            _music_transcription_duration(
                source_duration,
                music_track_source is not None,
                self.settings.max_long_source_seconds,
            )
            if profile == "music" else source_duration
        )
        music_context_seconds = max(0.0, transcript_duration - source_duration)
        speed = float(private.get("music_track_speed", 1.0)) if music_track_source is not None and not preserve_voice else 1.0
        planning_duration = source_duration
        target = self._resolve_batch_target(job, private, planning_duration)
        if preserve_voice and music_voice_track is not None:
            voice_state = private["music_voice_stem"]
            voice_identity = f"{voice_state['source_hash']}:{voice_state['model_identity']}:{voice_state['stem_hash']}"
            transcription_source_hash = hashlib.sha256(voice_identity.encode()).hexdigest()
        elif music_track_source is not None:
            transcription_source_hash = _media_fn("music_transcription_source_hash")(
                sha256_file(music_track_source), speed, transcript_duration,
            )
        else:
            source_hash = str(private.get("source_hash") or sha256_file(source))
            private["source_hash"] = source_hash
            transcription_source_hash = source_hash
        language = private.get("transcription_language", "en")
        decode_profile = "speech" if preserve_voice else profile
        beam = self.settings.music_whisper_beam_size if decode_profile == "music" else self.settings.whisper_beam_size
        cache_key = transcription_cache_key(
            transcription_source_hash,
            self.settings,
            profile=decode_profile,
            language=language,
            beam_size=beam,
            word_timestamps=True,
            vad_filter=True if preserve_voice else None,
        )
        transcript = private.get("transcript")
        if transcript and private.get("transcript_cache_key") != cache_key:
            # A persisted checkpoint is reusable only when it was produced by
            # the exact same decoding profile. Legacy checkpoints without an
            # identity are intentionally re-decoded.
            transcript = None
            private.pop("transcript", None)
        if not transcript:
            if not self._cooperate(job):
                self._save(job)
                return
            transcript = self.db.cache_get(cache_key)
            if transcript:
                if preserve_voice:
                    self.complete_step(job, "audio", detail="Isolated narration stem ready; validated transcript cache reused", private=private)
                else:
                    self.skip_step(job, "audio", detail="Validated transcript cache reused", private=private)
                    job.warnings.append("Reused a validated local transcript cache entry.")
            else:
                self.start_step(job, "audio", detail="Extracting 16 kHz mono audio", label="Preparing audio for transcription", progress=12, private=private)
                audio_path = self.settings.data_path / "jobs" / job.id / "transcription" / "audio-16k.wav"
                if preserve_voice and music_voice_track is not None:
                    audio = media_module.extract_audio_16k(
                        music_voice_track, self.settings, output=audio_path,
                        duration=transcript_duration,
                        cancellation_callback=lambda: not self._cooperate(job),
                    )
                elif music_track_source is not None:
                    audio = _media_fn("extract_music_audio_16k")(
                        music_track_source, self.settings, output=audio_path, speed=speed,
                        duration=transcript_duration,
                        cancellation_callback=lambda: not self._cooperate(job),
                    )
                else:
                    audio = media_module.extract_audio_16k(
                        transcript_source, self.settings, output=audio_path,
                    )
                self.complete_step(job, "audio", detail="16 kHz mono audio prepared", private=private)
                transcript = self._transcribe_with_stages(job, audio, transcript_duration, private)
                if profile == "music" and isinstance(transcript, dict):
                    diagnostics = transcript.setdefault("diagnostics", {})
                    if isinstance(diagnostics, dict):
                        diagnostics["source_duration_seconds"] = round(source_duration, 3)
                        diagnostics["context_after_source_seconds"] = round(music_context_seconds, 3)
                self.db.cache_put(cache_key, now_iso(), transcript)
            private["transcript"] = transcript
            private["transcript_cache_key"] = cache_key
            self._save(job, private)
            self.complete_step(job, "transcribe", detail=self._transcript_detail(transcript, source_duration=source_duration, music=profile == "music" and not preserve_voice, narration=preserve_voice), private=private)
        words = transcript["words"]
        boundary_truncated_words: list[dict[str, Any]] = []
        if profile == "music":
            diagnostics = transcript.get("diagnostics") if isinstance(transcript.get("diagnostics"), dict) else {}
            invalid_count = int(diagnostics.get("invalid_timing_count") or 0)
            if invalid_count:
                warning = (
                    f"Music transcription returned {invalid_count} word(s) with invalid timing; "
                    "they were kept in the transcript diagnostics and excluded from clip boundaries."
                )
                if warning not in job.warnings:
                    job.warnings.append(warning)
            if preserve_voice:
                # Strict narration planning filters malformed timing without
                # changing the raw cached transcript or its diagnostics.
                timed_words = _timed_words(words)
                boundary_truncated_words = [
                    word for word in timed_words
                    if float(word["start"]) < planning_duration < float(word["end"])
                ]
                words = [
                    {**word, "end": min(float(word["end"]), planning_duration)}
                    for word in timed_words if float(word["start"]) < planning_duration
                ]
            else:
                boundary_truncated_words = [
                    word for word in words
                    if float(word.get("start", 0)) < planning_duration < float(word.get("end", 0))
                ]
                words = [
                    {**word, "end": min(float(word["end"]), planning_duration)}
                    for word in words
                    if float(word.get("start", 0)) < planning_duration and float(word.get("end", 0)) > 0
                ]
        if preserve_voice and job.clips:
            # A saved plan with invalid unpublished windows previously failed
            # the pre-render guard forever, because retry skipped replanning
            # whenever clips existed.  Reconcile those checkpoints here.
            self._repair_saved_music_plan(job, private, words, planning_duration)
        if not job.clips:
            if not self._cooperate(job):
                self._save(job)
                return
            candidates = (
                self._plan_smart_candidates(job, private, words, local_only=True)
                if preserve_voice else
                select_music_candidates(words, job.style, target, float(private["min_duration"]), float(private["max_duration"]))
                if profile == "music" else
                self._plan_smart_candidates(job, private, words)
            )
            if profile == "music" and not preserve_voice:
                self.start_step(job, "local_planning", detail="Grouping timed words into lyric lines", label="Grouping lyric lines locally", progress=33, private=private)
                self.complete_step(job, "local_planning", detail=f"{len(candidates)} duration-bounded lyric windows planned", private=private)
            self.start_step(job, "select", detail="Selecting complete moments", label="Finding coherent, complete moments", progress=34, private=private)
            if not candidates and (preserve_voice or private.get("batch_mode", job.batch_mode) != "high_volume"):
                if preserve_voice:
                    raise MediaError("Isolated narration did not contain enough timed speech for the requested duration; choose a shorter clip or a source with a longer spoken passage")
                if profile == "music":
                    raise MediaError("The lyric transcript did not contain a timed, non-overlapping line group inside the requested duration range")
                raise MediaError("The transcript did not contain a valid complete moment inside the requested duration range")
            if profile == "music" and candidates and not preserve_voice:
                requested_count = int(private["count"])
                unique_candidates = list(candidates)
                duplicate_count = max(0, requested_count - len(unique_candidates))
                if duplicate_count:
                    candidates = [unique_candidates[index % len(unique_candidates)] for index in range(requested_count)]
                    warning = (
                        f"Music found {len(unique_candidates)} valid unique lyric windows and repeated "
                        f"{duplicate_count} window(s) to fill {requested_count} requested clips."
                    )
                    if warning not in job.warnings:
                        job.warnings.insert(0, warning)
            if len(candidates) < target and private.get("batch_mode", job.batch_mode) == "high_volume" and not preserve_voice:
                requested_count = int(private.get("count", target))
                final_target, reason = _high_volume_shortfall(requested_count, len(candidates), source_duration, "timed-transcript")
                job.effective_target = final_target
                private["effective_target"] = final_target
                job.cap_explanation = reason
                private["cap_explanation"] = reason
                project = self.db.get_project(job.project_id)
                if project:
                    project.effective_target = final_target
                    project.cap_explanation = reason
                    self.db.save_project(project)
                candidates = _spread_temporal_items(candidates, final_target)
                job.warnings.append(reason)
                self._save(job, private)
            elif len(candidates) < int(private["count"]):
                if preserve_voice:
                    job.warnings.append(
                        f"Found {len(candidates)} valid non-overlapping narration windows instead of {private['count']}; the source held no more complete speech inside the requested duration range."
                    )
                elif profile == "music":
                    job.warnings.append(f"Found {len(candidates)} valid unique lyric windows instead of {private['count']}; repeated valid windows to fill the requested count.")
                else:
                    job.warnings.append(f"Found {len(candidates)} valid clips instead of {private['count']}; complete boundaries were prioritised over filler.")
            # select_candidates falls back to chunking the transcript when no
            # sentence run fits the requested range, and that fallback cannot
            # honour the floor. Saying so keeps a short cut from reading as if
            # it satisfied the requested duration.
            requested_minimum = float(private["min_duration"])
            short = [item for item in candidates if item.end - item.start < requested_minimum - 0.05]
            if short and profile != "music":
                job.warnings.append(
                    f"{len(short)} clip(s) are shorter than the requested {requested_minimum:g}s minimum "
                    f"(shortest {min(item.end - item.start for item in short):.1f}s); the transcript held no longer complete moment."
                )
            clips: list[Clip] = []
            for index, candidate in enumerate(candidates, 1):
                clip = clip_from_candidate(candidate, index)
                clip.id = str(uuid.uuid4())
                clip.music_track = job.music_track if profile == "music" else None
                if profile == "music":
                    clip.music_audio_mode = job.music_audio_mode
                    clip.music_song_gain = job.music_song_gain
                    clip.music_original_audio_gain = job.music_original_audio_gain
                excerpt = " ".join(str(word["text"]) for word in candidate.words)
                clip.visual_label = visual_concept(excerpt)
                # The source renderer uses source footage plus real library
                # media only; it never burns the planner's text-card fallback.
                clip.fallback_used = False
                clips.append(clip)
            job.clips = clips
            job.total_items = len(clips)
            job.planned_count = len(clips)
            self._save(job, private)
            self.complete_step(job, "select", detail=f"{len(clips)} moments selected", private=private)
            if profile != "music":
                self.start_step(job, "boundaries", detail="Verifying clip boundaries against the source timeline", label="Verifying clip boundaries", progress=36, private=private)
                for clip in clips:
                    if clip.start < 0 or clip.end > float(metadata["duration"]) + 1e-6 or clip.end <= clip.start:
                        raise MediaError(f"Clip {clip.index} falls outside the source timeline")
                self.complete_step(job, "boundaries", detail=f"{len(clips)} boundaries verified", private=private)
        if profile == "music" and job.clips:
            self._verify_music_boundaries(
                job, private, planning_duration, allow_identical=not preserve_voice,
            )
        self._generate_youtube_metadata(job, private, words if isinstance(private.get("transcript"), dict) else [])
        self._generate_hook_text(job, private, words if isinstance(private.get("transcript"), dict) else [])
        if profile == "music":
            _assign_music_treatments(job, private, self._save)
            _validate_music_windows(
                job.clips, planning_duration,
                float(private["min_duration"]), float(private["max_duration"]),
                allow_identical=not preserve_voice,
            )
        self._snapshot_video_overlays(job, private, words)
        if music_track_source is not None:
            self.start_step(job, "render", detail="Preparing the background song for clip rendering", label="Preparing replacement song audio", progress=39, private=private)
            last_music_track_heartbeat = time.monotonic()

            def music_track_cancelled() -> bool:
                nonlocal last_music_track_heartbeat
                if not self._cooperate(job):
                    return True
                now = time.monotonic()
                if now - last_music_track_heartbeat >= 5:
                    job.last_heartbeat_at = now_iso()
                    self._save(job, private)
                    last_music_track_heartbeat = now
                return False

            render_speed = float(private.get("music_track_speed", speed))
            music_track = _media_fn("prepare_music_track")(
                music_track_source,
                self.settings.data_path / "jobs" / job.id / "transcription" / f"music-{render_speed:.2f}.mp3",
                render_speed, self.settings, duration=source_duration,
                cancellation_callback=music_track_cancelled,
            )
        output_dir = self.settings.data_path / "jobs" / job.id / "clips"
        output_dir.mkdir(parents=True, exist_ok=True)
        for position, clip in enumerate(job.clips, 1):
            if clip.state == "complete":
                continue
            if not self._cooperate(job):
                self._save(job)
                return
            render_step = self._step_by_id(job, "render")
            clip.state = "rendering"
            clip.error = None
            completed_before = sum(1 for item in job.clips if item.state == "complete")
            self._apply_step(job, render_step, status="active", detail=f"Rendering clip {position} of {len(job.clips)}", current=completed_before or None, total=len(job.clips))
            job.state = "active"
            job.stage = "render"
            job.stage_label = f"Rendering clip {position} of {len(job.clips)}"
            job.progress = 40 + (position - 1) / max(len(job.clips), 1) * 54
            job.current_item = completed_before
            job.total_items = len(job.clips)
            self._save(job, private)  # Rendering takes minutes, so the page needs this label now.
            output = output_dir / f"{position:02d}-{safe_filename(clip.opening_line[:36], 'short')}.mp4"
            subtitles_enabled = bool(private.get("burn_subtitles", private.get("subtitles_enabled", job.burn_subtitles)))
            # Reviewed cue edits take precedence over the generated transcript
            # when this job is a source-only regeneration or a retry.
            clip_words = _render_words_for_clip(private, clip, words)
            if profile == "music":
                clipped_final_word = any(
                    clip.start <= float(word.get("start", 0)) < clip.end
                    and float(word.get("end", 0)) > planning_duration
                    for word in boundary_truncated_words
                )
                if clipped_final_word:
                    warning = "A lyric word continues beyond the source video and may be cut off in this clip."
                    clip.caption_qa_warnings = list(dict.fromkeys([*clip.caption_qa_warnings, warning]))
                    clip.review_required = True
                    clip.review_reason = clip.review_reason or "The final lyric may be truncated by the source video boundary."
                clip.caption_cues = [CaptionCue.model_validate(cue) for cue in media_module.music_caption_cues(clip_words, clip.start, clip.end)]
                if clip.caption_revision == 0:
                    uncertain = sum(
                        cue.confidence is None or cue.confidence < 0.35
                        for cue in clip.caption_cues
                    )
                    if uncertain:
                        warning = f"{uncertain} lyric word(s) have low ASR confidence; check them against the audio."
                        clip.caption_qa_warnings = list(dict.fromkeys([*clip.caption_qa_warnings, warning]))
                        clip.review_required = True
            overlays, provenance = self._video_overlay_for_clip(job, clip, private)
            # Provenance describes media actually composited into this source
            # clip. Remove legacy/generated-card records and replace any prior
            # library match when a retry resolves the clip again.
            clip.provenance = [record for record in clip.provenance if record.provider not in {"local-text-card", "personal-library"}]
            clip.provenance.extend(provenance)
            clip.fallback_used = False
            try:
                render_kwargs = {
                    "start": clip.start, "end": clip.end, "aspect": private["aspect_ratio"],
                    "has_audio": bool(metadata["audio"]),
                    "muted": bool(private.get("muted", False)), "volume": float(private.get("volume", 1.0)),
                    "filter_preset": str(private.get("filter_preset", "none")), "filter_intensity": float(private.get("filter_intensity", 1.0)),
                    "tint_color": str(private.get("tint_color", "#d58a55")), "tint_opacity": _private_tint_opacity(private.get("tint_opacity")),
                    "text_overlays": private.get("text_overlays", []),
                    # Keep transcript words available to render_clip so it can write
                    # downloadable SRT/VTT sidecars even when visual burn-in is off.
                    "words": clip_words,
                    **({"hook_text": clip.hook_text} if clip.hook_text else {}),
                    "visuals": [], "overlays": overlays, "settings": self.settings, "style": job.style,
                    **_centered_partial_fill_kwargs(render_clip, centered_partial_fill_eligible(job, private, metadata)),
                    **({"embed_subtitles": True} if private.get("embed_subtitles", job.embed_subtitles) else {}),
                    **_subscribe_render_kwargs(render_clip, private.get("subscribe_animation")),
                    **_creator_render_kwargs(render_clip, youtube_creator_credit(job, private)),
                    **_format_render_kwargs(render_clip, job_content_format(job, private)),
                    **_presentation_render_kwargs(render_clip, private),
                    **_editing_render_kwargs(render_clip, private, job.source_profile),
                    "subtitles_enabled": subtitles_enabled,
                    **_reaction_policy_render_kwargs(render_clip, private, job.source_profile, subtitles_enabled),
                    **(_music_render_kwargs(
                        render_clip,
                        (private.get("music_presentation") or {}).get("subtitle_theme", "clean"),
                        clip.music_top_text, clip.music_treatment,
                        (private.get("music_presentation") or {}).get("lyric_animation"),
                        (private.get("music_presentation") or {}).get("hook_text_format"),
                    ) if profile == "music" else {}),
                    **({"music_track": music_track, "music_track_speed": 1.0} if music_track else {}),
                    **({"music_voice_track": music_voice_track} if music_voice_track else {}),
                    **({"music_audio_mode": job.music_audio_mode, "music_song_gain": job.music_song_gain, "music_original_audio_gain": job.music_original_audio_gain} if job.source_profile == "music" else {}),
                }
                try:
                    render_clip(source, output, **_compatible_render_kwargs(render_clip, render_kwargs))
                except TypeError as exc:
                    if "unexpected keyword argument 'style'" not in str(exc):
                        raise
                    # Compatibility for editor/test render adapters from older jobs.
                    render_kwargs.pop("style", None)
                    render_clip(source, output, **render_kwargs)
                job, clip, _ = self._publish_output(job, clip, output, private)
            except Exception as exc:
                clip = clip.model_copy(update={"state": "failed", "error": redact(str(exc)), "selected": False})
                job.clips = [clip if c.id == clip.id else c for c in job.clips]
            rendered = sum(1 for item in job.clips if item.state == "complete")
            self._apply_step(job, render_step, status="active", detail=f"{rendered} of {len(job.clips)} rendered", current=rendered)
            job.current_item = rendered
            self._save(job, private)
        successful = [clip for clip in job.clips if clip.state == "complete"]
        failed = [clip for clip in job.clips if clip.state == "failed"]
        self._finish_render_steps(job, private, successful, failed, output_dir, "clip(s)", "clips ready")

    def _transcribe_fast_window(self, job: Job, private: dict[str, Any], source: Path, clip: Clip, output_dir: Path) -> list[dict[str, Any]]:
        """Transcribe only one selected window; returned timings are clip-relative."""
        source_hash = str(private.get("source_hash") or sha256_file(source))
        private["source_hash"] = source_hash
        language = private.get("transcription_language", "en")
        cache_key = (
            f"fast-transcript:v2:{source_hash}:{clip.start:.6f}:{clip.end:.6f}:"
            f"{self.settings.whisper_model}:{self.settings.whisper_device}:"
            f"{self.settings.whisper_compute_type}:beam{self.settings.whisper_beam_size}:words1:language={language}"
        )
        transcripts = private.setdefault("fast_transcripts", {})
        cached = self.db.cache_get(cache_key)
        if isinstance(cached, dict) and isinstance(cached.get("words"), list):
            if isinstance(transcripts, dict):
                transcripts[cache_key] = cached["words"]
            return cached["words"]
        if isinstance(transcripts, dict) and isinstance(transcripts.get(cache_key), list):
            return transcripts[cache_key]
        if not self._cooperate(job):
            raise media_module.TranscriptionCancelled("Fast caption transcription cancelled")
        audio = media_module.extract_audio_16k(
            source, self.settings,
            output=output_dir.parent / "transcription" / f"{clip.id}-audio-16k.wav",
            start=clip.start,
            duration=clip.duration,
            cancellation_callback=lambda: not self._cooperate(job),
        )
        render_step = self._step_by_id(job, "render")
        model_detail = "Preparing local caption model" if media_module.is_whisper_model_cached(self.settings) else "Downloading local caption model (real progress begins after download)"
        self._apply_step(job, render_step, status="active", detail=f"{model_detail} — selected fast window {clip.index}", current=0, total=1)
        self._save(job, private)
        transcript = media_module.transcribe(
            audio, self.settings,
            progress_callback=lambda fraction, _: self._fast_transcription_progress(job, private, fraction),
            cancellation_callback=lambda: not self._cooperate(job),
            word_timestamps=True,
            language=language,
        )
        words = [
            word
            for word in media_module.caption_words_for_clip(transcript.get("words", []), 0, clip.duration)
        ]
        self.db.cache_put(cache_key, now_iso(), {"words": words})
        if isinstance(transcripts, dict):
            transcripts[cache_key] = words
        self._save(job, private)
        return words

    def _fast_transcription_progress(self, job: Job, private: dict[str, Any], fraction: float) -> None:
        step = self._step_by_id(job, "render")
        self._apply_step(job, step, status="active", detail=f"Transcribing selected fast window ({min(100, max(0, int(fraction * 100)))}%)")
        self._save(job, private)

    def _process_clip_fast(self, job: Job, private: dict[str, Any]) -> None:
        source = self._source(job, private)
        if not self._cooperate(job):
            self._save(job)
            return
        metadata = _saved_source_metadata(private)
        if metadata is None:
            self.start_step(job, "probe", detail="Running FFprobe validation", label="Validating source for fast cuts", progress=10, private=private)
            metadata = probe_source(job, private, source, self.settings)
            private["source_metadata"] = metadata
            self.complete_step(job, "probe", detail=_probe_detail(metadata), private=private)
        target = self._resolve_batch_target(job, private, float(metadata["duration"]))
        for warning in _source_quality_warnings(metadata):
            if warning not in job.warnings:
                job.warnings.append(warning)
        if not self._cooperate(job):
            self._save(job)
            return
        if job.clips:
            timeline_duration = float(metadata["duration"])
            if "trim_start" in private:
                requested_start = float(private["trim_start"])
                requested_end = private.get("trim_end")
                if not math.isfinite(requested_start) or requested_start < 0 or requested_start >= timeline_duration:
                    raise MediaError(f"Start trim must fall within the {timeline_duration:.2f}-second source")
                resolved_end = timeline_duration if requested_end is None else float(requested_end)
                if not math.isfinite(resolved_end) or resolved_end <= requested_start or resolved_end > timeline_duration:
                    raise MediaError(f"End trim must be greater than start and within the {timeline_duration:.2f}-second source")
                if len(job.clips) != 1:
                    raise MediaError("A source trim can only be applied to its single editor clip")
                job.clips[0] = job.clips[0].model_copy(update={"start": requested_start, "end": resolved_end, "duration": resolved_end - requested_start})
            else:
                for clip in job.clips:
                    start, end = float(clip.start), float(clip.end)
                    if not math.isfinite(start) or not math.isfinite(end):
                        raise MediaError(f"Clip {clip.index} has a non-finite saved boundary; retry planning before rendering")
                    if start < 0 or end <= start or end > timeline_duration:
                        raise MediaError("A persisted fast-cut window falls outside the validated source timeline")
            job.total_items = len(job.clips)
            self._save(job, private)
        if not job.clips:
            is_long_form = job_content_format(job, private) == "long"
            plan_label = "Planning deterministic landscape scenes" if is_long_form else "Planning neutral fast-cut windows"
            self.start_step(job, "plan", detail=plan_label, label=plan_label, progress=28, private=private)
            high_volume = private.get("batch_mode", job.batch_mode) == "high_volume"
            plan_name = ("plan_long_form_high_volume_windows" if is_long_form else "plan_fast_high_volume_windows") if high_volume else ("plan_long_form_windows" if is_long_form else "plan_fast_windows")
            plan = _media_fn(plan_name)
            windows, warning = plan(
                metadata["duration"], target, float(private["min_duration"]),
                float(private["max_duration"]), self.settings.fast_guard_seconds,
            )
            if warning:
                if isinstance(warning, str):
                    job.warnings.append(warning)
                else:
                    job.warnings.extend(str(item) for item in warning)
            if high_volume and len(windows) < target:
                requested_count = int(private.get("count", target))
                effective, reason = _high_volume_shortfall(requested_count, len(windows), float(metadata["duration"]), "source-timeline")
                job.effective_target = effective
                job.cap_explanation = reason
                private["effective_target"] = effective
                private["cap_explanation"] = reason
                project = self.db.get_project(job.project_id)
                if project:
                    project.effective_target = effective
                    project.cap_explanation = reason
                    self.db.save_project(project)
                job.warnings.append(reason)
                windows = windows[:effective]
                self._save(job, private)
            if not windows:
                raise MediaError("The source did not contain a window long enough for a fast cut")
            job.clips = [
                Clip(
                    id=str(uuid.uuid4()), index=index, state="queued", start=start, end=end,
                    duration=end - start, opening_line=(f"Scene {index:02d}" if is_long_form else f"Cut {index:02d}"), score=None,
                )
                for index, (start, end) in enumerate(windows, 1)
            ]
            job.total_items = len(job.clips)
            job.planned_count = len(job.clips)
            self._save(job, private)
            self.complete_step(job, "plan", detail=f"{len(job.clips)} {'landscape scenes' if is_long_form else 'windows'} planned across the source", private=private)
        output_dir = self.settings.data_path / "jobs" / job.id / "clips"
        output_dir.mkdir(parents=True, exist_ok=True)
        render = _media_fn("render_fast_clip")
        has_audio = bool(metadata["audio"])
        target_width, target_height = media_module.dimensions(str(private["aspect_ratio"]))
        source_dimensions = _displayed_dimensions(metadata)
        if source_dimensions and min(source_dimensions) < min(target_width, target_height):
            warning = f"Source is {source_dimensions[0]}×{source_dimensions[1]}, below the {target_width}×{target_height} delivery canvas; output was upscaled and may have reduced detail."
            if warning not in job.warnings:
                job.warnings.append(warning)
        if not has_audio:
            warning = "Source has no audio; exported fast clips without captions."
            if warning not in job.warnings:
                job.warnings.append(warning)
        for position, clip in enumerate(job.clips, 1):
            if clip.state == "complete":
                continue
            if not self._cooperate(job):
                self._save(job)
                return
            render_step = self._step_by_id(job, "render")
            clip.state = "rendering"
            clip.error = None
            completed_before = sum(1 for item in job.clips if item.state == "complete")
            self._apply_step(job, render_step, status="active", detail=f"Rendering fast cut {position} of {len(job.clips)}", current=completed_before or None, total=len(job.clips))
            job.state = "active"
            job.stage = "render"
            job.stage_label = f"Rendering {'landscape scene' if job_content_format(job, private) == 'long' else 'fast cut'} {position} of {len(job.clips)}"
            job.progress = 40 + (position - 1) / max(len(job.clips), 1) * 54
            job.current_item = completed_before
            job.total_items = len(job.clips)
            self._save(job, private)  # Rendering takes minutes, so the page needs this label now.
            output = output_dir / f"{position:02d}-cut.mp4"
            subtitles_requested = bool(private.get("burn_subtitles", private.get("subtitles_enabled", job.burn_subtitles)))
            embed_subtitles_requested = bool(private.get("embed_subtitles", job.embed_subtitles))
            caption_options_requested = subtitles_requested or embed_subtitles_requested or bool(private.get("caption_downloads_enabled", False)) or bool(private.get("caption_review_enabled", False))
            captions_enabled = job_processing_mode(job, private) != "fast"
            reviewed_words = _reviewed_caption_words_for_clip(private, clip) if private.get("source_only_regeneration") else None
            if reviewed_words is not None and (subtitles_requested or embed_subtitles_requested):
                captions_enabled = True
            subtitles_enabled = subtitles_requested and captions_enabled
            embed_subtitles = embed_subtitles_requested and captions_enabled
            words: list[dict[str, Any]] = reviewed_words or []
            try:
                captions_required = captions_enabled and caption_options_requested
                if caption_options_requested and not captions_enabled and has_audio:
                    warning = "Fast mode skips caption transcription and rendering; choose Smart mode for captions."
                    if warning not in job.warnings:
                        job.warnings.append(warning)
                if reviewed_words is None and captions_required and has_audio:
                    try:
                        words = self._transcribe_fast_window(job, private, source, clip, output_dir)
                    except media_module.TranscriptionCancelled:
                        raise
                    except MediaError as exc:
                        detail = redact(str(exc))
                        if "No speech was detected" in detail:
                            warning = f"Clip {clip.index}: No speech detected; exported without captions."
                        else:
                            warning = f"Clip {clip.index}: Local captioning unavailable; exported without captions. ({detail})"
                        job.warnings.append(warning)
                render_kwargs: dict[str, Any] = {"start": clip.start, "end": clip.end, "aspect": private["aspect_ratio"], "has_audio": has_audio, "settings": self.settings, "muted": bool(private.get("muted", False)), "volume": float(private.get("volume", 1.0)), "filter_preset": str(private.get("filter_preset", "none")), "filter_intensity": float(private.get("filter_intensity", 1.0)), "tint_color": str(private.get("tint_color", "#d58a55")), "tint_opacity": _private_tint_opacity(private.get("tint_opacity")), "text_overlays": private.get("text_overlays", []), **_centered_partial_fill_kwargs(render, centered_partial_fill_eligible(job, private, metadata)), **_subscribe_render_kwargs(render, private.get("subscribe_animation"))}
                if embed_subtitles:
                    render_kwargs["embed_subtitles"] = True
                # Style is a rendering input even when there are no caption words;
                # otherwise Fast silently falls back to the renderer's default look.
                render_kwargs.update({"words": words, "style": job.style, "subtitles_enabled": subtitles_enabled})
                render_kwargs.update(_creator_render_kwargs(render, youtube_creator_credit(job, private)))
                render_kwargs.update(_format_render_kwargs(render, job_content_format(job, private)))
                render_kwargs.update(_presentation_render_kwargs(render, private))
                render_kwargs.update(_editing_render_kwargs(render, private, job.source_profile))
                render_kwargs.update(_reaction_policy_render_kwargs(render, private, job.source_profile, subtitles_enabled))
                if job.source_profile == "music":
                    render_kwargs.update({"music_audio_mode": job.music_audio_mode, "music_song_gain": job.music_song_gain, "music_original_audio_gain": job.music_original_audio_gain})
                render(source, output, **_compatible_render_kwargs(render, render_kwargs))
                job, clip, _ = self._publish_output(job, clip, output, private)
            except Exception as exc:
                clip = clip.model_copy(update={"state": "failed", "error": redact(str(exc)), "selected": False})
                job.clips = [clip if c.id == clip.id else c for c in job.clips]
            rendered = sum(1 for item in job.clips if item.state == "complete")
            self._apply_step(job, render_step, status="active", detail=f"{rendered} of {len(job.clips)} rendered", current=rendered)
            job.current_item = rendered
            self._save(job, private)
        successful = [clip for clip in job.clips if clip.state == "complete"]
        failed = [clip for clip in job.clips if clip.state == "failed"]
        result_label = "landscape scene(s)" if job_content_format(job, private) == "long" else "fast cut(s)"
        ready_label = "landscape clips ready" if job_content_format(job, private) == "long" else "fast cuts ready"
        self._finish_render_steps(job, private, successful, failed, output_dir, result_label, ready_label)

    async def delete_project(self, project_id: str, *, delete_assets: bool = False, allow_protected: bool = False):
        """Stop a project's workers before deleting their durable records.

        The marker is visible to every cooperative checkpoint immediately. The
        synchronous deletion then waits for each job lock, so no worker can
        publish or upsert a job after its project has been removed. Protected
        media remains guarded unless the explicit global Library purge opts in.
        """
        with self._deletion_lock:
            if not self.db.get_project(project_id):
                raise KeyError(project_id)
            self._deleting_projects.add(project_id)
        try:
            return await asyncio.to_thread(self._delete_project_records, project_id, delete_assets, allow_protected)
        finally:
            with self._deletion_lock:
                self._deleting_projects.discard(project_id)

    def _delete_project_records(self, project_id: str, delete_assets: bool = False, allow_protected: bool = False):
        jobs = [job for job in self.db.list_jobs() if job.project_id == project_id]
        locks = [self.job_locks[job.id] for job in sorted(jobs, key=lambda item: item.id)]
        for lock in locks:
            lock.acquire()
        try:
            if delete_assets:
                unreferenced_paths, bytes_reclaimed = self.db.delete_project_everywhere_with_stats(project_id, allow_protected=allow_protected)
            else:
                unreferenced_paths, bytes_reclaimed = [], 0
                self.db.delete_project(project_id)
        finally:
            for lock in reversed(locks):
                lock.release()
            for job in jobs:
                self.job_locks.pop(job.id, None)
        warnings: list[str] = []
        blobs_deleted = len(unreferenced_paths)
        for job in jobs:
            try:
                directory = confined(self.settings.data_path, "jobs", job.id)
                if directory.is_symlink():
                    directory.unlink(missing_ok=True)
                elif directory.exists():
                    shutil.rmtree(directory)
            except (OSError, ValueError) as exc:
                logger.warning("Could not remove deleted job workspace: %s", redact(str(exc)))
                warnings.append("Some deleted project workspaces could not be removed from disk.")
        for relative in unreferenced_paths:
            try:
                target = confined(self.settings.data_path, *relative.split("/"))
                if bytes_reclaimed == 0 and target.is_file():
                    try:
                        bytes_reclaimed += target.stat().st_size
                    except OSError:
                        pass
                target.unlink(missing_ok=True)
            except (OSError, ValueError) as exc:
                logger.warning("Could not remove unreferenced project blob: %s", redact(str(exc)))
                warnings.append("Some deleted media files could not be removed from disk.")
        return {"bytes_reclaimed": bytes_reclaimed, "blobs_deleted": blobs_deleted, "warnings": list(dict.fromkeys(warnings))}

    async def purge_library_content(self):
        """Remove all Library content after the API has checked job safety.

        Project-linked media goes through the same coordinated deletion path as
        ordinary project deletion, with protected media overridden only for this
        explicit global operation. Remaining assets are removed in one database
        transaction after all linked projects have committed their deletion.
        """
        blocked_states = {"queued", "active", "paused", "stalled", "recovered"}
        blocked = [job for job in self.db.list_jobs() if job.state in blocked_states]
        if blocked:
            raise ValueError("Library content cannot be purged while processing jobs are queued or running")

        assets = self.db.list_assets(include_archived=True)
        project_ids = sorted({asset.source_project_id for asset in assets if asset.source_project_id and self.db.get_project(asset.source_project_id)})
        assets_deleted = 0
        projects_deleted = 0
        blobs_deleted = 0
        bytes_reclaimed = 0
        warnings: list[str] = []
        for project_id in project_ids:
            assets_deleted += sum(1 for asset in assets if asset.source_project_id == project_id)
            result = await self.delete_project(project_id, delete_assets=True, allow_protected=True)
            projects_deleted += 1
            blobs_deleted += result["blobs_deleted"]
            bytes_reclaimed += result["bytes_reclaimed"]
            warnings.extend(result["warnings"])

        ordinary_assets_deleted, paths, ordinary_bytes = await asyncio.to_thread(self.db.purge_library_assets)
        assets_deleted += ordinary_assets_deleted
        blobs_deleted += len(paths)
        bytes_reclaimed += ordinary_bytes
        for relative in paths:
            try:
                target = confined(self.settings.data_path, *relative.split("/"))
                if ordinary_bytes == 0 and target.is_file():
                    try:
                        bytes_reclaimed += target.stat().st_size
                    except OSError:
                        pass
                target.unlink(missing_ok=True)
            except (OSError, ValueError) as exc:
                logger.warning("Could not remove unreferenced Library blob: %s", redact(str(exc)))
                warnings.append("Some deleted media files could not be removed from disk.")
        return {
            "assets_deleted": assets_deleted,
            "projects_deleted": projects_deleted,
            "blobs_deleted": blobs_deleted,
            "bytes_reclaimed": max(0, bytes_reclaimed),
            "warnings": list(dict.fromkeys(warnings)),
        }

    def prune_retained_jobs(self) -> int:
        """Prune only terminal job workspaces while retaining durable job records.

        Published media remains in the content-addressed Library, allowing old
        clips to remain playable after the transient job directory is removed.
        """
        terminal = {"complete", "failed", "partial", "cancelled_kept"}
        cutoff = datetime.now(timezone.utc) - timedelta(days=self.settings.retention_days)
        pruned = 0
        retained = 0
        for job in self.db.list_jobs():
            if job.state not in terminal:
                continue
            try:
                updated = datetime.fromisoformat(job.updated_at.replace("Z", "+00:00"))
                if updated.tzinfo is None:
                    updated = updated.replace(tzinfo=timezone.utc)
            except ValueError:
                updated = datetime.min.replace(tzinfo=timezone.utc)
            retain_by_count = retained < self.settings.max_retained_jobs
            retained += 1
            if retain_by_count and updated >= cutoff:
                continue
            with self._state_lock:
                with self._queue_lock:
                    if job.id in self._queued_ids or job.id in self._running_ids:
                        continue
                current = self.db.get_job(job.id)
                if not current or current.state not in terminal:
                    continue
                lock = self.job_locks[job.id]
                if not lock.acquire(blocking=False):
                    continue
            removed_workspace = False
            try:
                directory = confined(self.settings.data_path, "jobs", job.id)
                if directory.is_symlink():
                    directory.unlink(missing_ok=True)
                    pruned += 1
                    removed_workspace = True
                elif directory.is_dir():
                    shutil.rmtree(directory)
                    pruned += 1
                    removed_workspace = True
            except (OSError, ValueError) as exc:
                logger.warning("Could not prune job workspace %s: %s", job.id, redact(str(exc)))
            finally:
                lock.release()
                if removed_workspace:
                    # Terminal workspaces are never reprocessed; dropping the lock
                    # keeps long-lived engines from retaining one entry per job id.
                    self.job_locks.pop(job.id, None)
        return pruned

    async def control(self, job_id: str, action: str) -> Job:
        job = self.db.get_job(job_id)
        if not job:
            raise KeyError(job_id)
        if job.mode == "script":
            raise RetiredScriptJobError("Legacy jobs are read-only and cannot be controlled")
        if self._project_is_deleting(job.project_id):
            raise ProjectDeletingError("This project is being deleted")
        if action == "retry-import":
            private = self.db.get_job_private(job.id)
            if job.state not in {"failed", "stalled", "cancelled_kept"}:
                raise MediaError("This import is already queued or running")
            if not can_retry_import(job, private):
                raise MediaError("This project has no YouTube import to retry")
            if self.queue.full():
                raise QueueFullError("The local render queue is full. Wait for an active job or raise S6_MAX_QUEUED_JOBS.")
            previous_job = job.model_copy(deep=True)
            previous_private = copy.deepcopy(private)
            private["retry_import"] = True
            retry_source = bool(private.get("url"))
            retry_stage = "source" if retry_source else "music_track"
            retry_label = "Retrying YouTube import" if retry_source else "Retrying background song download"
            job.state, job.stage, job.stage_label, job.error = "queued", retry_stage, retry_label, None
            if job.download_progress:
                job.download_progress = job.download_progress.model_copy(update={"phase": "retrying", "message": "Retry queued; retained partial will be resumed"})
            for step in job.steps:
                if step.id == "source" and private.get("url"):
                    step.status, step.started_at, step.completed_at, step.detail = "pending", None, None, "Retrying YouTube import"
                elif step.id == "music_track" and private.get("music_track_url"):
                    step.status, step.started_at, step.completed_at, step.detail = "pending", None, None, "Retrying background song download"
                elif step.status in {"active", "failed"}:
                    step.status, step.started_at, step.completed_at, step.detail = "pending", None, None, "Waiting for source retry"
            # Persist the requeue before exposing the id to a worker. Otherwise a
            # fast worker can observe the old cancelled checkpoint and _save() will
            # (correctly for ordinary work) restore cancelled_kept.
            self._save(job, private)
            try:
                await self.enqueue(job.id)
            except QueueFullError:
                self._save(previous_job, previous_private)
                raise
            return job
        if action == "switch-fast":
            with self._deletion_lock:
                if job.project_id in self._deleting_projects:
                    raise ProjectDeletingError("This project is being deleted")
                if self.queue.full():
                    raise QueueFullError("The local render queue is full. Wait before switching to fast cut.")
                new_job = self._switch_to_fast(job)
            await self.enqueue(new_job.id)
            return new_job
        if action == "pause":
            with self._state_lock:
                job = self.db.get_job(job_id) or job
                if job.state in {"queued", "active", "recovered"}:
                    job.state, job.stage_label = "paused", "Paused after current safe checkpoint"
                    active = next((step for step in job.steps if step.status == "active"), None)
                    if active and active.detail and not active.detail.startswith("Paused — "):
                        active.detail = f"Paused — {active.detail}"
                self._save(job, _check_deleting=False)
                return job
        if action == "resume":
            should_enqueue = False
            previous_job: Job | None = None
            with self._state_lock:
                job = self.db.get_job(job_id) or job
                if job.state == "paused":
                    previous_job = job.model_copy(deep=True)
                    job.state, job.stage_label = "queued", "Queued to resume from checkpoint"
                    should_enqueue = True
                self._save(job, _check_deleting=False)
            if should_enqueue:
                try:
                    await self.enqueue(job.id)
                except QueueFullError:
                    # A job already assigned to a worker (or waiting in _cooperate)
                    # wakes from the saved "queued" state without a new slot.
                    with self._queue_lock:
                        assigned = job.id in self._running_ids
                    if not assigned and not self.job_locks[job.id].locked():
                        if previous_job is not None:
                            self._save(previous_job)
                        raise
            return job
        if action == "stop-keep":
            with self._state_lock:
                job = self.db.get_job(job_id) or job
                if job.state not in {"complete", "failed"}:
                    with self._queue_lock:
                        self._queued_ids.discard(job.id)
                        try:
                            self._pending_order.remove(job.id)
                        except ValueError:
                            pass
                    job.state, job.stage_label = "cancelled_kept", "Stopped; completed outputs kept"
                    if job.download_progress and job.download_progress.phase not in {"complete", "failed"}:
                        job.download_progress = job.download_progress.model_copy(update={"phase": "stopped_partial", "message": "Stopped by user; partial download retained"})
                    completed_outputs = sum(1 for clip in job.clips if clip.state == "complete" and clip.output_name)
                    for step in job.steps:
                        if step.status == "active":
                            detail = "Stopped by user"
                            if step.id == "render" and job.clips:
                                detail = f"Stopped by user; {completed_outputs} of {len(job.clips)} rendered"
                            self._apply_step(job, step, status="skipped", detail=detail)
                        elif step.status == "pending":
                            if step.id == "verify" and completed_outputs:
                                self._apply_step(job, step, status="complete", detail=f"{completed_outputs} completed outputs verified")
                            else:
                                self._apply_step(job, step, status="skipped", detail="Stopped by user")
                self._save(job, _check_deleting=False)
                return job
        if action == "retry-failed":
            with self._queue_lock:
                running = job.id in self._running_ids
            lock = self.job_locks[job.id]
            if running or not lock.acquire(blocking=False):
                raise MediaError("This job is still finishing; wait a moment and retry")
            try:
                if self._project_is_deleting(job.project_id):
                    raise ProjectDeletingError("This project is being deleted")
                with self._state_lock:
                    self._apply_pending_retry_rollback(job_id)
                    job = self.db.get_job(job_id)
                    if not job:
                        raise KeyError(job_id)
                    if job.state not in {"partial", "failed"}:
                        raise MediaError("Only a finished job with failed outputs can be retried")
                    has_retryable_work = (
                        any(clip.state != "complete" for clip in job.clips)
                        or job.stage == "failed"
                        or any(step.status == "failed" for step in job.steps)
                    )
                    if job.state == "partial" and not has_retryable_work:
                        raise MediaError("There are no failed outputs to retry")
                    with self._queue_lock:
                        already_queued = job.id in self._queued_ids
                    if not already_queued and self.queue.full():
                        raise QueueFullError("The local render queue is full. Wait for an active job or raise S6_MAX_QUEUED_JOBS.")
                    previous_job = job.model_copy(deep=True)
                    current_project = self.db.get_project(job.project_id)
                    previous_project = current_project.model_copy(deep=True) if current_project else None
                    for clip in job.clips:
                        if clip.state in {"failed", "rendering"}:
                            clip.state, clip.error = "queued", None
                    job.state, job.stage_label, job.error = "queued", "Retrying failed outputs", None
                    preserve_voice = job.source_profile == "music" and job.music_audio_mode.value == "replace_music_keep_voice"
                    self._reset_steps_for_retry(job, recheck_boundaries=preserve_voice)
                    # Persist before enqueue so workers see queued clips, and never
                    # overwrite a concurrent worker's terminal checkpoint afterwards.
                    try:
                        self._save(job, _check_deleting=False)
                    except Exception:
                        self._restore_retry_snapshot(previous_job, previous_project)
                        raise
            finally:
                lock.release()
            try:
                await self.enqueue(job.id)
            except BaseException:
                with self._queue_lock:
                    still_scheduled = job.id in self._queued_ids or job.id in self._running_ids
                if not still_scheduled:
                    self._restore_retry_snapshot(previous_job, previous_project, raise_on_db_error=True)
                raise
            return self.db.get_job(job.id) or job
        raise MediaError(f"Unknown job control action: {action}")

    async def retry_clip(self, job_id: str, clip_id: str) -> Job:
        job = self.db.get_job(job_id)
        if not job:
            raise KeyError(job_id)
        if job.mode == "script":
            raise RetiredScriptJobError("Legacy jobs are read-only and cannot be controlled")
        if self._project_is_deleting(job.project_id):
            raise ProjectDeletingError("This project is being deleted")
        with self._queue_lock:
            running = job.id in self._running_ids
        lock = self.job_locks[job.id]
        if running or not lock.acquire(blocking=False):
            raise MediaError("This job is still finishing; wait a moment and retry")
        try:
            if self._project_is_deleting(job.project_id):
                raise ProjectDeletingError("This project is being deleted")
            with self._state_lock:
                self._apply_pending_retry_rollback(job_id)
                job = self.db.get_job(job_id)
                if not job:
                    raise KeyError(job_id)
                clip = next((item for item in job.clips if item.id == clip_id), None)
                if not clip:
                    raise LookupError(clip_id)
                if job.state not in {"partial", "failed"}:
                    raise MediaError("Only a finished job with failed outputs can be retried")
                if clip.state != "failed":
                    raise MediaError("Only failed clips can be retried")
                with self._queue_lock:
                    already_queued = job.id in self._queued_ids
                if not already_queued and self.queue.full():
                    raise QueueFullError("The local processing queue is full. Try the clip retry again shortly.")
                previous_job = job.model_copy(deep=True)
                current_project = self.db.get_project(job.project_id)
                previous_project = current_project.model_copy(deep=True) if current_project else None
                clip.state, clip.error = "queued", None
                job.state, job.stage_label, job.error = "queued", "Retrying one failed clip", None
                preserve_voice = job.source_profile == "music" and job.music_audio_mode.value == "replace_music_keep_voice"
                self._reset_steps_for_retry(job, recheck_boundaries=preserve_voice)
                try:
                    self._save(job, _check_deleting=False)
                except Exception:
                    self._restore_retry_snapshot(previous_job, previous_project)
                    raise
        finally:
            lock.release()
        try:
            await self.enqueue(job.id)
        except BaseException:
            with self._queue_lock:
                still_scheduled = job.id in self._queued_ids or job.id in self._running_ids
            if not still_scheduled:
                self._restore_retry_snapshot(previous_job, previous_project, raise_on_db_error=True)
            raise
        return self.db.get_job(job.id) or job

    # DO-NOT-CHANGE: creates a NEW job reusing the same source; old job stays cancelled_kept
    def _switch_to_fast(self, job: Job) -> Job:
        with self._deletion_lock:
            if job.project_id in self._deleting_projects:
                raise ProjectDeletingError("This project is being deleted")
        if job.mode != "clip":
            raise SwitchFastError("Only clip projects can switch to fast cut")
        if job.source_profile == "music":
            raise SwitchFastError("Music / sung vocals requires Smart transcription and cannot switch to fast cut")
        if job.state in {"complete", "cancelled_kept"}:
            raise SwitchFastError("This job has finished; start a new fast cut instead")
        private = self.db.get_job_private(job.id)
        if not (private.get("source_path") or private.get("url")):
            raise SwitchFastError("No reusable source is available for this job")
        job.state = "cancelled_kept"
        job.stage = "cancelled"
        job.stage_label = "Replaced by a fast cut of the same source"
        job.error = None
        for step in job.steps:
            if step.status in {"pending", "active"}:
                self._apply_step(job, step, status="skipped", detail="Replaced by a fast cut of the same source")
        self._save(job)
        new_private = dict(private)
        new_private["processing_mode"] = "fast"
        new_private["presentation"] = {"version": 1, "caption": "legacy"}
        # A fast cut skips captions: keep the picture filter, drop what only captions can honour.
        fast_editing = sanitize_for_uncaptioned_path(private.get("editing_presentation"))
        if fast_editing is not None:
            new_private["editing_presentation"] = fast_editing
        new_private["library_folder_id"] = job.library_folder_id
        new_private.pop("transcript", None)
        new_id = str(uuid.uuid4())
        new_job = Job(
            id=new_id, project_id=job.project_id, library_folder_id=job.library_folder_id,
            source_blob_id=job.source_blob_id, mode="clip", content_format=job.content_format, processing_mode="fast",
            execution_policy=job.execution_policy if job_allows_provider(job, private) else "engine_only",
            requested_count=job.requested_count, batch_mode=job.batch_mode, effective_target=job.effective_target,
            cap_explanation=job.cap_explanation, state="queued", stage="queued", stage_label="Queued on this machine",
            progress=0, style=job.style, burn_subtitles=bool(new_private.get("burn_subtitles", job.burn_subtitles)), steps=self._fast_steps(),
            editing_presentation=EditingPresentationConfig.model_validate(fast_editing) if fast_editing is not None else None,
        )
        self.db.save_job(new_job, new_private)
        self._save(new_job)
        project = self.db.get_project(job.project_id)
        if project:
            project.latest_job_id = new_id
            project.state = "queued"
            project.updated_at = now_iso()
            self.db.save_project(project)
        return new_job

    def build_export(self, job_id: str, clip_ids: list[str]) -> Path:
        job = self.db.get_job(job_id)
        if not job:
            raise KeyError(job_id)
        selected = set(clip_ids)
        chosen = sorted(
            (clip for clip in job.clips if clip.id in selected and clip.state == "complete" and clip.output_name),
            key=lambda clip: (clip.index, clip.id),
        )
        if not chosen:
            raise ValueError("No successful selected clips are available to export")
        project = self.db.get_project(job.project_id)
        title = safe_archive_title(project.name if project else None)
        export_sources: list[tuple[Clip, Path]] = []
        for clip in chosen:
            try:
                source = confined(self.settings.data_path, "jobs", job.id, "clips", str(clip.output_name))
            except ValueError:
                continue
            temporary = source.name.startswith(".") or any(marker in source.stem.casefold() for marker in (".partial", ".uploading", ".tmp", ".temp", ".ytdl"))
            if temporary:
                continue
            if not (source.is_file() and not source.is_symlink() and source.stat().st_size > 0 and source.suffix.casefold() == ".mp4"):
                # Retention removes a job's transient workspace. Published clips
                # remain in their immutable Library blobs and must still export.
                relative = self.db.blob_relative_path(clip.blob_id) if clip.blob_id else None
                try:
                    source = confined(self.settings.data_path, *(relative or "").split("/"))
                except ValueError:
                    continue
            if source.is_file() and not source.is_symlink() and source.stat().st_size > 0 and source.suffix.casefold() == ".mp4":
                export_sources.append((clip, source))
        if not export_sources:
            raise ValueError("No completed MP4 videos are available to export")

        export_dir = self.settings.data_path / "exports" / job.id
        export_dir.mkdir(parents=True, exist_ok=True)
        output = export_dir / f"{title}.zip"
        manifest_outputs = []
        credits = []
        warning_summary = []
        # Additive, only for jobs that chose a presentation. Music only has a picture filter to report.
        editing_private = self.db.get_job_private(job.id).get("editing_presentation")
        editing_summary = manifest_summary(editing_private)
        if editing_summary is not None and job.source_profile == "music":
            editing_summary = {"version": editing_summary["version"], "video_filter": editing_summary["video_filter"]}
        for number, (clip, source) in enumerate(export_sources, 1):
            filename = f"{number:02d}-{safe_filename(source.stem, 'cut')}.mp4"
            manifest_outputs.append({
                "index": clip.index,
                "filename": filename,
                "title": clip.title,
                "description": clip.youtube_description or "",
                "duration_seconds": clip.duration,
                "dimensions": {"width": clip.width, "height": clip.height},
                "source_range_seconds": {"start": clip.start, "end": clip.end},
                "creator_credit": clip.creator_credit,
                "hook_text": clip.hook_text,
                "library_asset_id": clip.library_asset_id,
                "blob_id": clip.blob_id,
                "provenance": [record.model_dump(mode="json") for record in clip.provenance],
                "music_track": clip.music_track.model_dump(mode="json") if clip.music_track else None,
                "music_audio": {"mode": clip.music_audio_mode.value, "song_gain": clip.music_song_gain, "original_audio_gain": clip.music_original_audio_gain},
                # Additive, Music jobs only: resolved choices (omitted options mean Original / Plain).
                **({
                    "music_presentation": {
                        "subtitle_theme": job.music_presentation.subtitle_theme if job.music_presentation else "clean",
                        "lyric_animation": (job.music_presentation.lyric_animation if job.music_presentation else None) or "legacy",
                        "hook_text_format": (job.music_presentation.hook_text_format if job.music_presentation else None) or "plain",
                    },
                    "music_top_text": clip.music_top_text or job.music_top_text,
                } if job.source_profile == "music" else {}),
                **({"editing_presentation": editing_summary} if editing_summary is not None else {}),
            })
            if clip.creator_credit or clip.provenance:
                credits.append({
                    "clip_index": clip.index,
                    "filename": filename,
                    "creator_credit": clip.creator_credit,
                    "provenance": [record.model_dump(mode="json") for record in clip.provenance],
                })
            if clip.caption_qa_warnings or clip.error:
                warning_summary.append({
                    "clip_index": clip.index,
                    "caption_warnings": clip.caption_qa_warnings,
                    "error": clip.error,
                })
        manifest = {
            "schema_version": 1,
            "project": {
                "id": project.id if project else None,
                "name": project.name if project else title,
                "mode": project.mode if project else job.mode,
                "source_kind": project.source_kind if project else None,
                "source_name": project.source_name if project else None,
                "source_creator": project.source_creator if project else None,
                "music_track": project.music_track.model_dump(mode="json") if project and project.music_track else None,
                "music_audio": {"mode": project.music_audio_mode.value, "song_gain": project.music_song_gain, "original_audio_gain": project.music_original_audio_gain} if project else None,
            },
            "job": {
                "id": job.id,
                "processing_mode": job.processing_mode,
                "content_format": job.content_format,
                "created_at": job.created_at,
                "updated_at": job.updated_at,
                "music_track": job.music_track.model_dump(mode="json") if job.music_track else None,
                "music_audio": {"mode": job.music_audio_mode.value, "song_gain": job.music_song_gain, "original_audio_gain": job.music_original_audio_gain},
                **({"editing_presentation": editing_summary} if editing_summary is not None else {}),
            },
            "outputs": manifest_outputs,
        }
        if job.music_track:
            credits.append({"music_track": job.music_track.model_dump(mode="json"), "licence": "User supplied soundtrack"})
        with zipfile.ZipFile(output, "w", compression=zipfile.ZIP_DEFLATED, allowZip64=True) as archive:
            for output_record, (_, source) in zip(manifest_outputs, export_sources, strict=True):
                archive.write(source, f"{title}/{output_record['filename']}")
            archive.writestr(f"{title}/manifest.json", json.dumps(manifest, ensure_ascii=False, indent=2, sort_keys=True) + "\n")
            archive.writestr(f"{title}/credits.json", json.dumps({"schema_version": 1, "credits": credits}, ensure_ascii=False, indent=2, sort_keys=True) + "\n")
            archive.writestr(f"{title}/warning-summary.json", json.dumps({"schema_version": 1, "job_warnings": job.warnings, "clips": warning_summary}, ensure_ascii=False, indent=2, sort_keys=True) + "\n")
        return output
