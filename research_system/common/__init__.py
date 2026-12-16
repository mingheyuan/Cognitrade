"""Shared, dependency-free conversions used by research and domain packs."""

from .failures import isolate_optional_operation
from .numbers import first_float, parse_bounded_float
from .records import (
    iter_records,
    parse_optional_record,
    parse_records,
    parse_required_list,
    parse_required_record,
    parse_section,
)
from .timeutil import timestamp_iso, utc_now_iso

__all__ = [
    "first_float",
    "isolate_optional_operation",
    "iter_records",
    "parse_bounded_float",
    "parse_optional_record",
    "parse_records",
    "parse_required_list",
    "parse_required_record",
    "parse_section",
    "timestamp_iso",
    "utc_now_iso",
]
