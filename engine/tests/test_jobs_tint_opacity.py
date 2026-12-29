from __future__ import annotations

import math

import pytest

from engine.jobs import _private_tint_opacity


def test_private_tint_opacity_rejects_non_finite_before_int_conversion() -> None:
    with pytest.raises(ValueError, match="NaN"):
        int(float("nan"))

    assert _private_tint_opacity(float("nan")) == 0
    assert _private_tint_opacity(float("inf")) == 0
    assert _private_tint_opacity(float("-inf")) == 0


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        (None, 0),
        (True, 0),
        (False, 0),
        (42, 42),
        (42.0, 42),
        (0, 0),
        (100, 100),
        (101, 0),
        (-1, 0),
        (42.5, 0),
        ("40", 0),
        ("not-a-number", 0),
    ],
)
def test_private_tint_opacity_accepts_only_whole_numbers_in_range(value: object, expected: int) -> None:
    assert _private_tint_opacity(value) == expected