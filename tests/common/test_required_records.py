"""Both required objects and partial feeds appear in historical snapshots."""

from __future__ import annotations

from types import MappingProxyType
from typing import NoReturn

import pytest

from research_system.common.records import (
    iter_record_items,
    parse_required_list,
    parse_required_mapping,
    parse_required_record,
)


def _unexpected_error() -> NoReturn:
    pytest.fail("the error factory must only run for an invalid input")


def test_required_objects_preserve_identity_and_mutability() -> None:
    item = {"symbol": "600000.SH"}
    readonly = MappingProxyType(item)
    rows = [item, None, item]
    assert parse_required_record(item, _unexpected_error) is item
    assert parse_required_mapping(readonly, _unexpected_error) is readonly
    assert parse_required_mapping(item, _unexpected_error) is item
    assert parse_required_list(rows, _unexpected_error) is rows


@pytest.mark.parametrize("invalid", [None, [], "", 0, False, MappingProxyType({"key": "value"})])
def test_required_json_record_preserves_original_error(invalid: object) -> None:
    calls: list[str] = []
    failure = ValueError("not a JSON object")

    def error() -> ValueError:
        calls.append("invalid")
        return failure

    with pytest.raises(ValueError) as raised:
        parse_required_record(invalid, error)
    assert raised.value is failure
    assert calls == ["invalid"]


@pytest.mark.parametrize("invalid", [[("stock", 1)], None, "text", 0])
def test_mapping_is_never_coerced_from_pairs(invalid: object) -> None:
    with pytest.raises(TypeError, match="missing holdings"):
        parse_required_mapping(invalid, lambda: TypeError("missing holdings"))


@pytest.mark.parametrize("invalid", [(), {}, None, False, "rows"])
def test_ordered_provider_list_excludes_other_iterables(invalid: object) -> None:
    with pytest.raises(ValueError, match="source_refs must be a list"):
        parse_required_list(invalid, lambda: ValueError("source_refs must be a list"))


def test_empty_objects_and_lists_can_be_present() -> None:
    assert parse_required_record({}, _unexpected_error) == {}
    assert parse_required_mapping({}, _unexpected_error) == {}
    assert parse_required_list([], _unexpected_error) == []


def test_partial_snapshot_records_keep_source_indices() -> None:
    raw = {"source": "thread"}
    rows = [None, raw, "not a record", {}, raw]
    assert list(iter_record_items(enumerate(rows))) == [(1, raw), (3, {}), (4, raw)]
