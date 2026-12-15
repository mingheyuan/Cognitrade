"""AKShare symbols, NumPy scalars and Chinese display units."""

from __future__ import annotations

import logging
import math
import re
from collections.abc import Mapping
from datetime import date, datetime
from typing import TypeVar

_LOGGER = logging.getLogger(__name__)


def normalize_ashare_symbol(symbol: str) -> str:
    normalized = str(symbol).strip().lower()
    if normalized.startswith(("sh", "sz", "bj")):
        return normalized
    if normalized.startswith(("6", "9")):
        return f"sh{normalized}"
    if normalized.startswith(("0", "2", "3")):
        return f"sz{normalized}"
    if normalized.startswith(("4", "8")):
        return f"bj{normalized}"
    return normalized


def normalize_value(value: object) -> object:
    # Only third-party scalar types such as numpy.float64 supply item().
    if hasattr(value, "item"):
        try:
            value = value.item()
        except (TypeError, ValueError, OverflowError, IndexError) as exc:
            # A multi-element SDK cell cannot be unboxed as a scalar.
            _LOGGER.warning("akshare.cell retained as text type=%s", type(exc).__name__)
            return str(value)
    elif isinstance(value, (datetime, date)):
        return value.isoformat()
    if isinstance(value, float) and math.isnan(value):
        return None
    return value


_Column = TypeVar("_Column")


def normalize_row(row: Mapping[_Column, object]) -> dict[str, object]:
    return {str(key): normalize_value(value) for key, value in row.items()}


_CN_UNIT_MULTIPLIERS: dict[str, float] = {
    "万亿": 1_000_000_000_000.0,
    "亿": 100_000_000.0,
    "万": 10_000.0,
}


def coerce_numeric(value: object) -> float | None:
    normalized = normalize_value(value)
    if normalized is None or normalized == "" or isinstance(normalized, bool):
        return None
    if isinstance(normalized, (int, float)):
        return float(normalized)
    return _parse_display_amount(str(normalized))


def _parse_display_amount(text: str) -> float | None:
    text = text.strip().replace(",", "")
    negative = False
    if text.startswith("(") and text.endswith(")"):
        negative = True
        text = text[1:-1].strip()
    if text.startswith("-"):
        negative = True
        text = text[1:].strip()
    percentage = text.endswith("%")
    if percentage:
        text = text[:-1].strip()
    multiplier = 1.0
    for unit, factor in _CN_UNIT_MULTIPLIERS.items():
        if text.endswith(unit):
            multiplier = factor
            text = text[: -len(unit)].strip()
            break
    compact = text.replace(" ", "")
    if not re.fullmatch(r"[0-9]+(?:\.[0-9]+)?", compact):
        return None
    parsed = float(compact) * multiplier
    if percentage:
        parsed = parsed / 100.0
    if negative:
        parsed = -parsed
    return parsed


def first_numeric(*values: object) -> float | None:
    for value in values:
        parsed = coerce_numeric(value)
        if parsed is not None:
            return parsed
    return None
