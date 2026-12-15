from __future__ import annotations

from copy import deepcopy

import pytest

from domain_packs.finance_ashare.tools.snapshots.quality import (
    apply_dimension_quality_contract,
    normalize_snapshot_quality,
    parse_dimension_observations,
    parse_pipeline_quality,
)


@pytest.mark.parametrize("failure", [{"_timeout": True}, {"error": "provider_timeout"}, {"_pipeline": {"quality": "error"}}])
def test_source_failure_is_distinct_from_field_availability(failure: dict[str, object]) -> None:
    snapshot = {"snapshot_type": "market", "facts": {"_uzi_raw_result": {"data": {"price": 5}, **failure}}}
    original = deepcopy(snapshot)
    result = apply_dimension_quality_contract(snapshot)
    assert result["quality_status"] == "data_gap"
    assert result["native_quality_status"] == "error"
    assert result["degrade_reasons"] == ["uzi_pipeline_error"]
    assert snapshot == original


def test_source_gap_list_remains_in_pipeline_order() -> None:
    envelope = {"_pipeline": {"quality": "error", "data_gaps": ["field-b", "field-a"], "error": "busy"}}
    row = {"snapshot_type": "kline", "facts": {"_uzi_raw_result": envelope}, "status": "rate_limited"}
    result = normalize_snapshot_quality(row)
    assert result["quality_status"] == "rate_limited"
    assert result["degrade_reason"] == "busy"
    assert result["missing_fields"] == ["field-b", "field-a"]


def test_only_empty_observations_are_filled_from_provider_facts() -> None:
    raw = {"price": 0, "symbol": None, "name": "原始名称"}
    facts = {"_uzi_raw_result": {"data": raw}, "price": 10, "symbol": "000001", "name": "其他名称",
             "availability": "available", "message": "diagnostic", "_note": "internal"}
    assert parse_dimension_observations({"facts": facts}) == {"price": 0, "symbol": "000001", "name": "原始名称"}
    assert raw["symbol"] is None


def test_excluded_disclosures_keep_their_historical_status() -> None:
    row = {"snapshot_type": "industry", "facts": {"availability": "historically_unavailable"}}
    result = normalize_snapshot_quality(row)
    assert result["quality_status"] == "data_gap"
    assert result["facts"]["availability"] == "historically_unavailable"
    assert result["scope"] == "sector"


def test_host_only_diagnostics_retain_order_and_exclude_duplicates() -> None:
    row = {
        "snapshot_type": "sector", "snapshot_date": "2026-11-12", "degrade_reason": "old",
        "missing_fields": ["a"], "degrade_reasons": ["old", "local"],
        "facts": {"data_gap": ["local", "missing"], "_uzi_raw_result": {
            "_pipeline": {"quality": "error", "data_gaps": ["a", "b"]},
        }},
    }
    original = deepcopy(row)
    result = normalize_snapshot_quality(row)
    assert result["quality_status"] == "data_gap"
    assert result["scope"] == "sector"
    assert result["data_period"] == "2026-11-12"
    assert result["missing_fields"] == ["a", "b"]
    assert result["degrade_reasons"] == ["old", "local", "missing", "uzi_pipeline_error"]
    assert row == original


def test_host_dimension_without_native_rules_has_no_quality_override() -> None:
    result = parse_pipeline_quality(snapshot_type="notice", symbol="600519", data={}, pipeline_meta={}, error="")
    assert result == (None, [], [])
