from __future__ import annotations

from engine.captions import caption_box, contrast_ratio, normalize_and_validate, qa_cues


def _cue(**values):
    return {"id": "cue-1", "start": 0.0, "end": 1.0, "text": "Reviewed phrase", **values}


def test_caption_qa_accepts_clean_cue() -> None:
    _, issues = normalize_and_validate([_cue()], 2)
    assert not [issue for issue in issues if issue["severity"] == "error"]


def test_caption_qa_rejects_timing_overlap_and_empty_text() -> None:
    _, issues = normalize_and_validate([_cue(text="  ", start=-1, end=-2), _cue(id="cue-2", start=.1, end=1)], 2)
    assert {issue["code"] for issue in issues if issue["severity"] == "error"} >= {"empty_text", "invalid_start", "invalid_end", "overlap"}


def test_caption_boxes_use_canonical_canvases() -> None:
    assert caption_box("9:16", 1, 10) is not None
    assert caption_box("4:5", 1, 10) is not None
    assert caption_box("1:1", 1, 10) is not None
    assert caption_box("16:9", 1, 10) is not None
    assert caption_box("bad", 1, 10) is None


def test_caption_contrast_is_deterministic() -> None:
    assert contrast_ratio("#ffffff", "#000000") == 21
    assert contrast_ratio("#000000", "#ffffff") == 21
    assert contrast_ratio("#ffffff", "bad") is None
    assert contrast_ratio("#ffffff", "#00000080") is None
    assert contrast_ratio("#ffffff80", "#000000") is None
    issues = qa_cues([_cue()], 2, foreground="#ffffff", background="#00000080")
    assert any(issue["code"] == "unknown_contrast" for issue in issues)
    issues = qa_cues([_cue()], 2, foreground="#777777", background="#777777")
    assert any(issue["code"] == "insufficient_contrast" for issue in issues)


def test_caption_warning_boundaries() -> None:
    issues = qa_cues([_cue(text="x" * 43)], 2)
    assert any(issue["code"] == "line_too_long" for issue in issues)
    issues = qa_cues([_cue(end=.19)], 2)
    assert any(issue["code"] == "too_short" for issue in issues)


def test_caption_normalization_preserves_line_breaks_for_readability_qa() -> None:
    cues, issues = normalize_and_validate([_cue(text="  First   line\r\nSecond\tline  ")], 2)
    assert cues[0]["text"] == "First line\nSecond line"
    assert not any(issue["code"] == "too_many_lines" for issue in issues)

    _, issues = normalize_and_validate([_cue(text="First\nSecond\nThird")], 2)
    assert any(issue["code"] == "too_many_lines" for issue in issues)


def test_caption_qa_rejects_non_finite_duration() -> None:
    """Corrupted clip metadata must not let timing checks pass via NaN or infinity."""
    absurd = _cue(end=1_000_000.0)
    for duration in (float("inf"), float("nan"), -1.0, 0.0):
        issues = qa_cues([absurd], duration)
        assert any(issue["code"] == "invalid_duration" and issue["severity"] == "error" for issue in issues)
        assert not any(issue["code"] == "overlap" for issue in issues)


def test_caption_qa_rejects_boolean_timestamps_and_duration() -> None:
    for values, duration, code in (
        ({"start": True, "end": 2.0}, 3, "invalid_start"),
        ({"end": True}, 2, "invalid_end"),
        ({}, True, "invalid_duration"),
    ):
        issues = qa_cues([_cue(**values)], duration)
        assert any(issue["code"] == code and issue["severity"] == "error" for issue in issues)


def test_caption_qa_ignores_out_of_range_end_when_tracking_overlap() -> None:
    """A cue past clip duration must not inflate the overlap tracker for later cues."""
    cues = [
        _cue(id="cue-1", start=0.0, end=2.0),
        _cue(id="cue-2", start=8.0, end=20.0),
        _cue(id="cue-3", start=3.0, end=5.0),
    ]
    issues = qa_cues(cues, duration=10.0)
    assert any(issue["code"] == "end_beyond_duration" and issue["cueId"] == "cue-2" for issue in issues)
    assert not any(issue["code"] == "overlap" and issue["cueId"] == "cue-3" for issue in issues)
