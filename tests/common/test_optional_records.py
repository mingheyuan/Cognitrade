"""Legacy JSON distinguishes absent records, empty results and read-only evidence."""

from types import MappingProxyType

import pytest

from research_system.common.records import (
    parse_optional_list,
    parse_optional_mapping,
    parse_optional_record,
    parse_record_field,
)
from research_system.market_data.ingestion import query_proof_errors
from research_system.market_data.report_manifests import bundle_hashes_for_symbols
from research_system.runtime.presentation.display import build_display_summary
from research_system.strategies.reports.canonical import parse_slim_result_row


@pytest.mark.parametrize("value", [None, False, 0, "{}", [], [("key", 1)]])
def test_non_object_fields_carry_no_record(value: object) -> None:
    assert parse_optional_record(value) is None
    assert parse_optional_mapping(value) is None
    assert parse_record_field(value, "data") is None


def test_read_only_provider_evidence_is_not_a_json_dictionary() -> None:
    value = MappingProxyType({"source": "archived"})
    assert parse_optional_mapping(value) is value
    assert parse_optional_record(value) is None
    assert parse_record_field({"data": value}, "data") is None
    assert query_proof_errors(value, label="field") == ["field requires a query proof object"]


def test_nested_empty_record_belongs_to_source() -> None:
    data: dict[str, object] = {}
    envelope = {"data": data}
    assert parse_optional_record(data) is data
    assert parse_optional_mapping(data) is data
    assert parse_record_field(envelope, "data") is data
    assert parse_record_field(envelope, "missing") is None


@pytest.mark.parametrize("value", [None, {}, False, "[]", (1, 2)])
def test_array_reader_does_not_convert_non_arrays(value: object) -> None:
    assert parse_optional_list(value) is None


def test_empty_array_is_an_observation() -> None:
    rows: list[object] = []
    assert parse_optional_list(rows) is rows
    rows.extend([1, None, 1])
    assert parse_optional_list(rows) is rows


def test_explicit_empty_report_does_not_display_outer_conclusion() -> None:
    payload = {"report": {}, "conclusion": "outer", "status": "completed"}
    assert build_display_summary(result_payload=payload, summary_payload=None) == "completed"
    payload.pop("report")
    assert build_display_summary(result_payload=payload, summary_payload=None) == "outer"


def test_optional_manifest_and_immutable_items() -> None:
    item = MappingProxyType({"symbol": "600000", "bundle_manifest_hash": "A" * 64})
    manifest: MappingProxyType[str, object] = MappingProxyType({"items": [None, [], item]})
    assert bundle_hashes_for_symbols(None, ["600000"]) == {}
    assert bundle_hashes_for_symbols(manifest, ["600000"]) == {"600000": "a" * 64}


def test_partial_review_keeps_empty_sections_and_copies_issues() -> None:
    issues = ["source unavailable"]
    raw = {"panel": {}, "self_review": {"issues": issues}, "synthesis": []}
    row = parse_slim_result_row(raw)
    issues.append("second opinion")
    assert row == {"panel": {}, "self_review": {"issues": ["source unavailable"]}}
    assert parse_slim_result_row("legacy") == "legacy"
