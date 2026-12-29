"""Deterministic caption normalization and QA shared by editing and rendering."""
from __future__ import annotations

import math
import re
from typing import Any, TypeGuard

_MAX_TEXT = 160
_MAX_CUES = 500
_MAX_LINE = 42
_MAX_LINES = 2
_MIN_DURATION = 0.20
_MAX_DURATION = 12.0
_MAX_WPS = 20.0
_SAFE_MARGIN = 0.05
_CANVAS = {"9:16": (1080, 1920), "4:5": (1080, 1350), "1:1": (1080, 1080), "16:9": (1920, 1080)}
# Conservative deterministic layout-risk estimate, not visual confirmation.
_SAFE_INSET_FRACTION = .05


def _is_number(value: Any) -> TypeGuard[int | float]:
    return isinstance(value, (int, float)) and not isinstance(value, bool)


def caption_box(aspect: str, lines: int, longest_line: int | str, *, presentation: str | None = None, style: str | None = None) -> tuple[float, float, float, float] | None:
    """Estimate caption bounds on the canonical canvas for its renderer."""
    canvas = _CANVAS.get(aspect)
    if not canvas:
        return None
    width, height = canvas
    line_count = len(longest_line) if isinstance(longest_line, str) else longest_line
    if presentation == "smart_speech_v1":
        scale = min(width, height) / 1080
        font = max(20, round(104 * scale))
        outline = max(1, round(6 * scale))
        margin_x = round(width * .06)
        box_width = min(width - 2 * margin_x, line_count * font * .60 + 2 * outline + 20)
        box_height = max(1, lines) * font * 1.15 + 2 * outline + 16
        center_y = height * .54
        left = (width - box_width) / 2
        return left, center_y - box_height / 2, left + box_width, center_y + box_height / 2
    if presentation == "smart_speech_v2":
        from pathlib import Path
        from .media import _emoji_layout_text, _font_advance_metrics, _libass_height_units

        selected = style if style in {"hype", "funny", "educational", "serious"} else "educational"
        font_sizes = {"hype": 104, "funny": 86, "educational": 68, "serious": 60}
        outlines = {"hype": 6, "funny": 6, "educational": 3, "serious": 1}
        files = {"hype": "montserrat/Montserrat-ExtraBoldItalic.ttf", "funny": "archivoblack/ArchivoBlack-Regular.ttf", "educational": "barlow/Barlow-Bold.ttf", "serious": "barlow/Barlow-Regular.ttf"}
        scale = min(width, height) / 1080
        font = max(20, round(font_sizes[selected] * scale))
        outline = max(1, round(outlines[selected] * scale))
        font_path = Path(__file__).parent / "fonts" / files[selected]
        units_per_em, advances = _font_advance_metrics(str(font_path))
        height_units = _libass_height_units(str(font_path))
        line_text = longest_line if isinstance(longest_line, str) else "M" * longest_line
        line_text = _emoji_layout_text(line_text)
        measured_width = sum(advances.get(ord(char), units_per_em * .6) for char in line_text) * font / height_units
        center_y = height * (.54 if selected == "hype" else .78)
        box_width = min(width * .88, measured_width + 2 * outline + 24)
        box_height = max(1, lines) * font * 1.2 + 2 * outline + 16
        left = (width - box_width) / 2
        return left, center_y - box_height / 2, left + box_width, center_y + box_height / 2
    scale = height / 1920
    font = max(28, round(64 * scale))
    outline = max(2, round(4 * scale))
    margin_x, margin_v = round(72 * width / 1080), round(118 * height / 1920)
    box_width = min(width - 2 * margin_x, line_count * font * .58 + 2 * outline + 16)
    box_height = max(1, lines) * font * 1.2 + 2 * outline + 16
    left = (width - box_width) / 2
    bottom = height - margin_v
    return left, bottom - box_height, left + box_width, bottom


def _rgba(value: str) -> tuple[float, float, float, float] | None:
    value = value.strip().lstrip("#")
    if len(value) not in (6, 8):
        return None
    try:
        channels = tuple(int(value[index:index + 2], 16) / 255 for index in range(0, len(value), 2))
    except ValueError:
        return None
    return (*channels[:3], channels[3] if len(channels) == 4 else 1.0)


def _luminance(rgb: tuple[float, float, float]) -> float:
    def linear(channel: float) -> float:
        return channel / 12.92 if channel <= .04045 else ((channel + .055) / 1.055) ** 2.4
    return .2126 * linear(rgb[0]) + .7152 * linear(rgb[1]) + .0722 * linear(rgb[2])


def contrast_ratio(foreground: str, background: str) -> float | None:
    fg, bg = _rgba(foreground), _rgba(background)
    if not fg or not bg:
        return None
    alpha = fg[3] + bg[3] * (1 - fg[3])
    if alpha <= 0:
        return None
    composite = tuple((fg[i] * fg[3] + bg[i] * bg[3] * (1 - fg[3])) / alpha for i in range(3))
    low, high = sorted((_luminance(composite), _luminance((bg[0], bg[1], bg[2]))))
    return (high + .05) / (low + .05)


def normalize_text(text: str) -> str:
    lines = text.replace("\r\n", "\n").replace("\r", "\n").split("\n")
    return "\n".join(re.sub(r"\s+", " ", line).strip() for line in lines).strip()


def qa_cues(cues: list[dict[str, Any]], duration: float, *, aspect: str = "9:16", foreground: str = "#FFFFFF", background: str = "#000000", presentation: str | None = None, style: str | None = None) -> list[dict[str, Any]]:
    findings: list[dict[str, Any]] = []
    duration_ok = _is_number(duration) and math.isfinite(duration) and duration > 0
    if not duration_ok:
        findings.append({
            "code": "invalid_duration",
            "severity": "error",
            "message": "Clip duration must be a finite positive number.",
        })
    previous_end = 0.0
    for index, cue in enumerate(cues):
        cue_id = str(cue.get("id", index))
        start, end = cue.get("start"), cue.get("end")
        text = normalize_text(str(cue.get("text", "")))
        def add(code: str, severity: str, message: str) -> None:
            findings.append({"code": code, "severity": severity, "cueId": cue_id, "cueIndex": index, "message": message})
        if not text:
            add("empty_text", "error", "Caption text is empty.")
        if not _is_number(start) or not math.isfinite(start) or start < 0:
            add("invalid_start", "error", "Caption start must be finite and non-negative.")
        if not _is_number(end) or not math.isfinite(end) or end <= (start if _is_number(start) else 0):
            add("invalid_end", "error", "Caption end must be greater than start.")
        elif duration_ok and end > duration:
            add("end_beyond_duration", "error", "Caption end exceeds clip duration.")
        if _is_number(start) and start < previous_end:
            add("overlap", "error", "Caption cues must not overlap.")
        valid_timing = (
            duration_ok
            and _is_number(start)
            and math.isfinite(start)
            and start >= 0
            and _is_number(end)
            and math.isfinite(end)
            and end > start
            and end <= duration
        )
        if valid_timing:
            span = end - start
            if span < _MIN_DURATION: add("too_short", "warning", "Caption cue is unusually short.")
            if span > _MAX_DURATION: add("too_long", "warning", "Caption cue is unusually long.")
            if len(text.split()) / span > _MAX_WPS: add("excessive_wps", "warning", "Caption reading speed is high.")
            previous_end = max(previous_end, end)
        confidence = cue.get("confidence")
        if confidence is None:
            add("missing_confidence", "warning", "Caption confidence is unavailable.")
        elif not isinstance(confidence, (int, float)) or not math.isfinite(confidence) or confidence < .65:
            add("low_confidence", "warning", "Caption confidence is low.")
        lines = text.split("\n")
        if any(len(line) > _MAX_LINE for line in lines): add("line_too_long", "warning", "Caption line is too long.")
        if len(lines) > _MAX_LINES: add("too_many_lines", "warning", "Caption has too many lines.")
        bounds = caption_box(aspect, len(lines), max(lines, key=len, default=""), presentation=presentation, style=style)
        if bounds:
            inset_x, inset_y = _CANVAS[aspect][0] * _SAFE_INSET_FRACTION, _CANVAS[aspect][1] * _SAFE_INSET_FRACTION
            left, top, right, bottom = bounds
            if left < inset_x or top < inset_y or right > _CANVAS[aspect][0] - inset_x or bottom > _CANVAS[aspect][1] - inset_y:
                add("safe_area_violation", "warning", "Estimated caption bounds exceed the canonical safe area.")
        if len(text) > _MAX_TEXT: add("text_too_long", "error", "Caption text exceeds the maximum length.")
    if len(cues) > _MAX_CUES:
        findings.append({"code": "too_many_cues", "severity": "error", "message": "Caption cue count exceeds the maximum."})
    ratio = contrast_ratio(foreground, background)
    if ratio is None:
        findings.append({"code": "unknown_contrast", "severity": "warning", "message": "Caption contrast cannot be determined from the configured colors."})
    elif ratio < 4.5:
        findings.append({"code": "insufficient_contrast", "severity": "warning", "message": "Caption contrast is below the configured accessibility threshold."})
    if aspect not in {"9:16", "4:5", "1:1", "16:9"}:
        findings.append({"code": "unsafe_area_unknown", "severity": "warning", "message": "Caption safe area is unknown for this output aspect."})
    return findings


def normalize_and_validate(cues: list[dict[str, Any]], duration: float, *, aspect: str = "9:16", presentation: str | None = None, style: str | None = None) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    normalized = [{**cue, "text": normalize_text(str(cue.get("text", "")))} for cue in cues]
    return normalized, qa_cues(normalized, duration, aspect=aspect, presentation=presentation, style=style)
