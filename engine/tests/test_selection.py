from __future__ import annotations

import json
import math

import pytest

from engine.selection import _score, _score_music, candidate_quality, select_candidates


def fixture_words() -> list[dict[str, object]]:
    words: list[dict[str, object]] = []
    vocabulary = ["Here", "is", "why", "this", "method", "works", "because", "each", "step", "is", "clear"]
    for index in range(220):
        text = vocabulary[index % len(vocabulary)]
        if index % 22 == 21:
            text += "."
        words.append({"text": text, "start": index * .46, "end": index * .46 + .4})
    return words


def test_candidates_are_deterministic_complete_and_non_overlapping() -> None:
    words = fixture_words()
    first = select_candidates(words, "educational", 4, 8, 24)
    second = select_candidates(words, "educational", 4, 8, 24)
    assert [(item.start, item.end, item.score.total) for item in first] == [(item.start, item.end, item.score.total) for item in second]
    assert first
    assert all(item.words[-1]["text"].endswith(".") for item in first)
    assert all(8 <= item.end - item.start <= 24 for item in first)
    for left, right in zip(first, first[1:]):
        assert left.end <= right.start


def test_score_penalties_are_itemized_without_changing_totals() -> None:
    words = [
        {"text": "Um", "start": 0.0, "end": 0.5},
        {"text": "like", "start": 0.5, "end": 1.0},
        {"text": "hello.", "start": 1.0, "end": 2.5},
    ]
    scored = _score(words, "serious", 4)
    assert scored.penalties == min(40, 2 * 4 + abs(2.5 - 4) / max(4, 1) * 15)
    assert [item.kind for item in scored.penalty_items or []] == ["filler_words", "length_off_target"]
    filler, length = scored.penalty_items or []
    assert filler.points == 8
    assert filler.filler_word_counts == {"um": 1, "like": 1}
    assert filler.points_per_word == 4
    assert length.points == abs(2.5 - 4) / max(4, 1) * 15
    assert length.speech_seconds == 2.5
    assert length.target_seconds == 4

    music_scored = _score_music(words, "serious", 4)
    assert music_scored.penalties == min(40, 2 * 3 + abs(2.5 - 4) / max(4, 1) * 15)
    assert music_scored.penalty_items[0].points_per_word == 3


def test_style_weights_change_auditable_ranking() -> None:
    words = fixture_words()
    educational = select_candidates(words, "educational", 1, 8, 24)[0]
    hype = select_candidates(words, "hype", 1, 8, 24)[0]
    assert educational.score.explanation.endswith("educational style weighting.")
    assert hype.score.explanation.endswith("hype style weighting.")
    assert educational.score.total != hype.score.total


def test_select_candidates_rejects_non_finite_duration_bounds() -> None:
    """Persisted or derived clip bounds must not crash local planning with Pydantic errors."""
    words = [{"text": "Hello world.", "start": 0.0, "end": 5.0, "confidence": 0.9}]
    for minimum, maximum in (
        (float("nan"), 30.0),
        (10.0, float("nan")),
        (float("inf"), 30.0),
    ):
        assert select_candidates(words, "funny", 2, minimum, maximum) == []
        assert select_candidates(words, "funny", 2, minimum, maximum, strict_bounds=True) == []


def test_selection_rejects_fractional_or_non_finite_clip_counts() -> None:
    """Private JSON can deserialize whole-number targets as floats; fractional counts must not ceil."""
    words = fixture_words()
    integer = select_candidates(words, "educational", 3, 8, 24)
    assert len(integer) == 3
    assert len(select_candidates(words, "educational", 3.0, 8, 24)) == 3
    for bad_count in (3.5, float("nan"), float("inf"), True):
        assert select_candidates(words, "educational", bad_count, 8, 24) == []
        assert select_candidates(words, "educational", bad_count, 8, 24, strict_bounds=True) == []


def test_speech_selection_filters_unusable_timestamps_without_mutating_input() -> None:
    """Smart clip planning calls select_candidates without strict_bounds. Whisper
    can still leave invalid timings in the cached transcript; they must not
    become non-finite clip windows or break provider JSON planning."""
    invalid = [
        {"text": "nan", "start": float("nan"), "end": 4.0},
        {"text": "negative", "start": -1.0, "end": 1.0},
        {"text": "zero", "start": 2.0, "end": 2.0},
        {"text": "missing", "end": 5.0},
        {"text": "infinite", "start": 6.0, "end": float("inf")},
    ]
    valid = [
        {"text": f"spoken{index}.", "start": float(index * 2), "end": index * 2 + 1.5}
        for index in range(20)
    ]
    noisy = [valid[0], *invalid[:2], *valid[1:5], *invalid[2:], *valid[5:]]
    before = list(noisy)

    expected = select_candidates(valid, "serious", 3, 8, 12)
    actual = select_candidates(noisy, "serious", 3, 8, 12)

    assert [(item.start, item.end) for item in actual] == [(item.start, item.end) for item in expected]
    assert noisy == before
    assert all(math.isfinite(item.start) and math.isfinite(item.end) for item in actual)
    json.dumps(
        [{"index": index, "start": item.start, "end": item.end} for index, item in enumerate(actual)],
        allow_nan=False,
    )


def test_short_source_fallback_returns_candidate_below_requested_minimum() -> None:
    """A source whose entire speech track is shorter than the requested minimum
    still yields a candidate: the no-candidate fallback chunks the transcript
    without the duration filter. Callers must therefore warn rather than let the
    cut read as if it satisfied the requested range (see JobManager._process)."""
    words = [
        {"text": "Welcome", "start": 0.0, "end": 0.4, "confidence": 0.9},
        {"text": "back.", "start": 0.4, "end": 0.96, "confidence": 0.9},
        {"text": "My", "start": 1.18, "end": 1.32, "confidence": 0.9},
        {"text": "guest", "start": 1.32, "end": 1.52, "confidence": 0.9},
        {"text": "tonight", "start": 1.52, "end": 1.9, "confidence": 0.9},
        {"text": "is", "start": 1.9, "end": 2.1, "confidence": 0.9},
        {"text": "the", "start": 2.1, "end": 2.3, "confidence": 0.9},
        {"text": "spokeswoman", "start": 2.3, "end": 3.1, "confidence": 0.9},
        {"text": "for", "start": 3.1, "end": 3.3, "confidence": 0.9},
        {"text": "the", "start": 3.3, "end": 3.5, "confidence": 0.9},
        {"text": "department.", "start": 3.5, "end": 5.48, "confidence": 0.9},
    ]
    picked = select_candidates(words, "serious", 2, 20, 60)
    assert picked, "the fallback must still offer the only available moment"
    assert picked[0].end - picked[0].start < 20


def test_ordinary_spoken_end_does_not_disqualify_selection_as_credits() -> None:
    from engine.selection import candidate_quality

    words = [
        {"text": text, "start": index * 0.5, "end": index * 0.5 + 0.4}
        for index, text in enumerate([
            "We", "will", "never", "know", "how", "this", "story", "will", "end.",
        ])
    ]
    assert candidate_quality(words) == (True, "", False)
    assert select_candidates(words, "serious", 1, 3, 10)


def _spoken(text: str) -> list[dict[str, object]]:
    return [
        {"text": word, "start": index * 0.5, "end": index * 0.5 + 0.4}
        for index, word in enumerate(text.split())
    ]


@pytest.mark.parametrize("line", [
    "We finished by the end of the day.",
    "The end result was better than expected.",
    "The ending surprised everyone.",
    "The end of part one was my favourite.",
    "Credit cards are expensive.",
    "The cast was great in this one.",
    "Cast iron pans last forever.",
    "I have written three books.",
    "The factory produced ten cars.",
    "It was directed by Nolan and written by his brother.",
    "Copyright law is complicated.",
    "Our product is coming soon to stores near you.",
])
def test_credit_vocabulary_inside_ordinary_speech_stays_eligible(line: str) -> None:
    for text in (line, f"Here is why this works. {line} That is all."):
        assert candidate_quality(_spoken(text)) == (True, "", False)


@pytest.mark.parametrize("line", [
    "The End.",
    "END.",
    "THE, END.",
    "End of part one.",
    "End credits.",
    "Cast and crew.",
    "Cast: Jane Doe, John Smith.",
    "End credits: Jane Doe, John Smith.",
    "Directed by: Jane Doe.",
    "Fin.",
    "Written and directed by Jane Doe.",
    "Directed by Jane Doe Produced by Acme Starring Tom.",
    "Starring Tom and Ann.",
    "A film by Jane Doe.",
    "Presented by Acme.",
    "Previously on Lost.",
    "Coming soon.",
    "Coming soon: the sequel.",
    "Copyright 2024 Acme.",
])
def test_title_card_sentences_are_rejected_wherever_they_appear(line: str) -> None:
    for text in (line, line.rstrip("."), f"Here is why this works. {line} That is all."):
        assert candidate_quality(_spoken(text)) == (False, "Likely title card or credit roll", False)



def _music_block(parts: list[str], word: float = .6, gap: float = .05, pause: float = 1.2) -> list[dict[str, Any]]:
    words: list[dict[str, Any]] = []
    cursor = 0.0
    for phrase in parts:
        for text in phrase.split():
            words.append({"text": text, "start": cursor, "end": cursor + word})
            cursor += word + gap
        cursor += pause
    return words


def test_music_styles_prefer_their_intended_lyric_window() -> None:
    from engine.selection import MUSIC_STYLE_WEIGHTS, STYLE_WEIGHTS, select_music_candidates

    blocks = {
        "hook": _music_block(["why never love the truth wow never always love"]),
        "energy": _music_block(["wow love hate crazy shocking huge wow love never always"]),
        "story": _music_block([
            "the river bends past old quiet fields",
            "where grandmother planted orchards",
            "and the harbor remembered every departure",
            "while lanterns drifted over the cold water",
        ]),
        "repetitive": _music_block(["la la la la la la la la la la la la"]),
    }
    intended = {"hype": "hook", "funny": "energy", "serious": "story", "educational": "story"}
    labels = {"hype": "Chorus", "funny": "Energy", "serious": "Storytelling", "educational": "Clear lyrics"}
    for style, winner in intended.items():
        scores = {}
        for name, words in blocks.items():
            chosen = select_music_candidates(words, style, 1, 3, 30)
            assert len(chosen) == 1, (style, name)
            scores[name] = chosen[0].score.total
            assert chosen[0].score.explanation.endswith(f"music {labels[style]} weighting.")
        assert max(scores, key=scores.get) == winner, (style, scores)
    # Speech weighting is unchanged and separate from the music table.
    assert STYLE_WEIGHTS["hype"]["hook"] == 1.55
    assert MUSIC_STYLE_WEIGHTS["hype"] is not STYLE_WEIGHTS["hype"]


def test_clip_from_candidate_ignores_non_finite_confidence_scores() -> None:
    """Whisper can emit NaN confidences; planning must not crash clip creation."""
    from engine.models import Clip
    from engine.selection import Candidate, _score, clip_from_candidate, select_candidates

    words = [
        {"text": f"spoken{index}.", "start": float(index * 2), "end": index * 2 + 1.5, "confidence": float("nan")}
        for index in range(15)
    ]
    mixed = [
        *words[:5],
        {"text": "grounded.", "start": 11.0, "end": 12.5, "confidence": 0.82},
        *words[5:],
    ]
    candidate = select_candidates(mixed, "serious", 1, 8, 20)[0]
    clip = clip_from_candidate(candidate, 1)
    assert isinstance(clip, Clip)
    assert clip.confidence == pytest.approx(0.82)
