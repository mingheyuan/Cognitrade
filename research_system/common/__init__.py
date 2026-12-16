"""Shared, dependency-free conversions used by research and domain packs."""

from .failures import isolate_optional_operation
from .numbers import first_float, parse_bounded_float
from .timeutil import timestamp_iso, utc_now_iso

__all__ = [
    "first_float",
    "isolate_optional_operation",
    "parse_bounded_float",
    "timestamp_iso",
    "utc_now_iso",
]
