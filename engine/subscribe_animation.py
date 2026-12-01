"""Versioned subscribe animation configuration and output-relative schedule."""

from collections.abc import Mapping
from math import isfinite
from pathlib import Path

ANIMATION_DURATION_SECONDS = 4.0
ANIMATION_CANVAS_WIDTH = 1536
ANIMATION_CANVAS_HEIGHT = 540
ANIMATION_BUTTON_WIDTH = 1026
# Conservative visible envelope in source pixels, including cursor and faint
# shadow fringes. All 120 frames are checked against this reservation.
ANIMATION_VISIBLE_TOP = 75
ANIMATION_VISIBLE_BOTTOM = 437
SCHEDULE_VERSION = 1
ANIMATION_ASSET = Path(__file__).parent / "assets" / "subscribe-click.mov"


def _lead_seconds(value: object) -> int | None:
    """Normalize short-form lead timing from persisted job JSON.

    Private job payloads are plain JSON, so ``short_form_lead_seconds`` can
    appear as ``5.0`` or ``10.0`` even when the UI sends integers. Reject
    booleans and any other unsupported value.
    """
    if isinstance(value, bool):
        return None
    try:
        number = float(value)
    except (TypeError, ValueError, OverflowError):
        return None
    if not isfinite(number) or number not in (5.0, 10.0):
        return None
    return int(number)


def schedule_subscribe_animation(
    duration: float,
    *,
    content_format: str = "short",
    config: Mapping[str, object] | None = None,
    animation_duration: float = ANIMATION_DURATION_SECONDS,
) -> tuple[tuple[float, float], ...]:
    """Return deterministic ``(start, cycle_duration)`` intervals in output seconds.

    Missing or unknown-version settings intentionally disable the feature for
    legacy records. Every returned interval is clamped to the finished output.
    Short form uses one end-relative occurrence. Long form gets a midpoint and
    an end-minus-30-second occurrence unless those are too close, in which case
    one occurrence is placed in the final five seconds.
    """
    if not isinstance(config, Mapping) or config.get("enabled") is not True:
        return ()
    if config.get("version") != SCHEDULE_VERSION:
        return ()
    try:
        length = float(duration)
        cycle = float(animation_duration)
    except (TypeError, ValueError, OverflowError):
        return ()
    lead = _lead_seconds(config.get("short_form_lead_seconds", 5))
    if not isfinite(length) or not isfinite(cycle) or length <= 0 or cycle <= 0 or lead is None:
        return ()
    cycle = min(cycle, length)

    if content_format != "long":
        start = max(0.0, length - lead)
        occurrence_duration = min(cycle, length - start)
        return ((round(start, 3), round(occurrence_duration, 3)),)

    def bounded(start: float) -> tuple[float, float]:
        start = min(max(0.0, start), length)
        return round(start, 3), round(min(cycle, length - start), 3)

    if length < cycle:
        return (bounded(max(0.0, length - min(5.0, length))),)

    occurrences = sorted((bounded(length / 2), bounded(length - 30.0)))
    first, second = occurrences
    gap = second[0] - (first[0] + first[1])
    if gap < 2.0:
        return (bounded(max(0.0, length - min(5.0, length))),)
    return tuple(occurrences)
