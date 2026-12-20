from __future__ import annotations

import json

import pytest

from engine.music_lyric_eval import read_timing_reference


def test_timing_reference_rejects_zero_duration_word(tmp_path) -> None:
    reference = tmp_path / "timing.json"
    reference.write_text(json.dumps([{"text": "word", "start": 1, "end": 1}]))

    with pytest.raises(ValueError, match="valid start/end"):
        read_timing_reference(reference)