"""Numeric conversions with explicit policies for provider and report fields."""

from __future__ import annotations

import math
import re
from decimal import Decimal, InvalidOperation
from typing import Any


def parse_python_float(value: Any) -> float | None:
    """Use Python numeric semantics, including booleans and non-finite values."""
    try:
        return float(value)
    except (TypeError, ValueError):
        # Non-numeric provider fields represent missing observations.
        return None


def parse_non_boolean_float(value: Any) -> float | None:
    """Keep non-finite numeric observations, but never turn flags into prices."""
    if isinstance(value, bool):
        return None
    return parse_python_float(value)


def to_float(value: Any) -> float | None:
    """Accept finite numeric values other than booleans."""
    number = parse_non_boolean_float(value)
    return number if number is not None and math.isfinite(number) else None


def first_float(*values: Any) -> float | None:
    """Return the first convertible non-boolean field, even when non-finite."""
    for value in values:
        number = parse_non_boolean_float(value)
        if number is not None:
            return number
    return None


def to_positive_float(value: Any) -> float | None:
    number = to_float(value)
    return number if number is not None and number > 0 else None


def to_nonnegative_float(value: Any) -> float | None:
    number = to_float(value)
    return number if number is not None and number >= 0 else None


def scaled_float(value: Any, factor: float) -> float | None:
    number = to_float(value)
    if number is None:
        return None
    result = number * factor
    return result if math.isfinite(result) else None


def parse_finite_float_with_flags(value: Any) -> float | None:
    """The financial statements adapter accepts true and false as 1 and 0."""
    number = parse_python_float(value)
    return number if number is not None and math.isfinite(number) else None


def parse_bounded_float(value: Any) -> float | None:
    try:
        return to_float(value)
    except OverflowError:
        # The pledge feed treats unrepresentable integers as missing.
        return None


def parse_float_with_missing_zero(value: Any) -> float | None:
    """The report display treats numeric zero as absent but retains the string '0'."""
    if value in (None, "", False):
        return None
    return parse_python_float(value)


def parse_sector_change(value: Any) -> float | None:
    try:
        return parse_float_with_missing_zero(value)
    except OverflowError:
        # An unrepresentable sector observation cannot be paired with its benchmark.
        return None


def first_yi_float(*values: Any) -> float | None:
    """Amounts are already in yi. Removing the unit must not rescale them."""
    for value in values:
        if isinstance(value, str):
            value = value.replace(",", "").replace("亿", "")
        number = parse_non_boolean_float(value)
        if number is not None:
            return number
    return None


def parse_percentage_points(value: Any) -> float | None:
    """UZI retains percentage points, so '5%' means 5."""
    return parse_python_float(str(value).replace(",", "").replace("%", ""))


def parse_decimal_amount(value: object) -> Decimal | None:
    """Keep exact disclosure amounts, including fractional cents."""
    try:
        amount = Decimal(re.sub(r"[\s,]", "", str(value)))
    except (InvalidOperation, ValueError, TypeError):
        # A printed disclosure cell can contain a dash or other non-numeric marker.
        return None
    return amount if amount.is_finite() else None
