from __future__ import annotations

from collections import UserDict
from collections.abc import Iterator
from types import MappingProxyType

import pytest

from research_system.common.records import iter_mappings, parse_record, parse_values


@pytest.mark.parametrize("value", [None, "", 0, False, [], {}])
def test_legacy_empty_fields_get_independent_containers(value: object) -> None:
    record = parse_record(value)
    rows = parse_values(value)
    assert record == {}
    assert rows == []
    record["job"] = "new"
    rows.append(None)
    assert parse_record(value) == {}
    assert parse_values(value) == []


def test_record_copy_preserves_order_and_nested_identity() -> None:
    nested = [{"price": None}]
    source = MappingProxyType({"rows": nested, "more": nested})
    result = parse_record(source)
    assert list(result) == ["rows", "more"]
    assert result["rows"] is result["more"] is nested
    del result["more"]
    assert len(source) == 2


def test_pair_stream_keeps_last_value_without_reordering_keys() -> None:
    pairs = iter([("status", "queued"), ("id", "01"), ("status", "active")])
    assert list(parse_record(pairs).items()) == [("status", "active"), ("id", "01")]
    assert list(pairs) == []


def test_values_preserve_scalar_rows_and_duplicates() -> None:
    items: list[object] = [None, 0, {"id": 1}, "x", "x"]
    rows = parse_values(iter(items))
    assert rows == items
    assert rows[2] is items[2]
    assert parse_values("ab") == ["a", "b"]


def test_malformed_nonempty_fields_raise_at_the_original_position() -> None:
    with pytest.raises(ValueError, match="element #1 has length 1"):
        parse_record([["id", "01"], ["bad"]])
    with pytest.raises(TypeError, match="not iterable"):
        parse_values(7)
    with pytest.raises(TypeError, match="not iterable"):
        parse_record(7)


def test_mapping_feed_filters_lazily_preserving_the_original_rows() -> None:
    first = UserDict({"id": 1})
    second = MappingProxyType({"id": 2})
    consumed: list[int] = []

    def rows() -> Iterator[object]:
        yield None
        yield first
        consumed.append(2)
        yield "gap"
        yield second

    valid = iter_mappings(rows())
    assert next(valid) is first
    assert not consumed
    assert next(valid) is second
    assert consumed == [2]
    assert list(valid) == []
