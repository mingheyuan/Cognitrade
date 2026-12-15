"""Conversion contracts frozen from the pre-P1 pricing and disclosure helpers."""

from __future__ import annotations

import math
from decimal import Decimal

import pytest

from research_system.adapters.vendors.akshare_utils import coerce_numeric
from research_system.common.numbers import (
    first_float,
    first_yi_float,
    parse_bounded_float,
    parse_decimal_amount,
    parse_finite_float_with_flags,
    parse_float_with_missing_zero,
    parse_non_boolean_float,
    parse_percentage_points,
    parse_python_float,
    parse_sector_change,
    scaled_float,
    to_float,
    to_nonnegative_float,
    to_positive_float,
)


@pytest.mark.parametrize(
    "value", [None, "", True, False, "1,234%", "NaN", math.nan, math.inf, -math.inf]
)
def test_finite_measurements(value: object) -> None:
    assert to_float(value) is None
    assert to_positive_float(value) is None
    assert to_nonnegative_float(value) is None
    assert scaled_float(value, 10000) is None


def test_zero_and_sign_survive_only_the_applicable_price_policy() -> None:
    assert to_float("-2.5") == -2.5
    assert to_nonnegative_float(-2.5) is None
    assert to_nonnegative_float("0") == 0.0
    assert to_positive_float("0") is None
    assert to_positive_float("0.5") == 0.5
    assert scaled_float("12.25", 10000) == 122500.0
    assert scaled_float("1e308", 10000) is None


def test_disclosed_amounts_and_percentages_have_different_units() -> None:
    assert coerce_numeric("1,234%") == 12.34
    assert parse_percentage_points("1,234%") == 1234.0
    assert parse_percentage_points(True) is None
    assert first_yi_float(None, "n/a", "1,234亿", 1) == 1234.0
    assert first_yi_float("1,234%", False, "2亿") == 2.0
    assert parse_decimal_amount(" 9,007,199,254,740,993.01 ") == Decimal(
        "9007199254740993.01"
    )
    assert parse_decimal_amount("—") is None
    assert parse_decimal_amount("NaN") is None


def test_selecting_an_observation_preserves_non_finite_and_zero_values() -> None:
    assert first_float() is None
    assert first_float(None, "", True, "bad", 0, 2) == 0
    assert first_float(None, False, "bad", 1.5, 3) == 1.5
    assert first_float(math.inf, 1) == math.inf
    first = first_float(True, "NaN", 3)
    assert first is not None and math.isnan(first)
    assert parse_non_boolean_float(True) is None
    assert parse_non_boolean_float("-inf") == -math.inf


def test_feed_specific_flags_and_display_zeros() -> None:
    assert parse_python_float(True) == 1.0
    assert parse_python_float(False) == 0.0
    assert parse_python_float("inf") == math.inf
    assert parse_finite_float_with_flags(False) == 0.0
    assert parse_finite_float_with_flags("inf") is None
    for parse in (parse_float_with_missing_zero, parse_sector_change):
        assert parse(0.0) is None
        assert parse("0") == 0.0
        assert parse(True) == 1.0
        assert parse(False) is None


def test_integer_overflow_is_missing_only_for_the_bounded_feeds() -> None:
    huge = 10**400
    assert parse_bounded_float(huge) is None
    assert parse_sector_change(huge) is None
    with pytest.raises(OverflowError):
        to_float(huge)
    with pytest.raises(OverflowError):
        parse_float_with_missing_zero(huge)
