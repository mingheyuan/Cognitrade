from __future__ import annotations

from copy import deepcopy
from datetime import UTC, date, datetime
from typing import Any

import pytest

from domain_packs.finance_ashare.tools.snapshots.pit import (
    bind_historical_failure,
    historical_capability_gap_snapshot,
    parse_point_in_time_snapshot,
)

DAY = date(2026, 11, 12)
CUTOFF = datetime(2026, 11, 12, 7, 30, tzinfo=UTC)


def project(kind: str, item: dict[str, Any]) -> dict[str, Any]:
    return parse_point_in_time_snapshot(
        {"snapshot_type": kind, "symbol": "600519", **item}, snapshot_type=kind, as_of_date=DAY, cutoff_at=CUTOFF,
    )


def test_requested_window_cannot_replace_actual_query_window() -> None:
    window = {"start": DAY.isoformat(), "end": DAY.isoformat()}
    row = project("market", {"facts": {"query_window": window}, "source_trace": [{"source_id": "fixture"}]})
    assert row["source_trace"][0]["query_window"] == window
    assert row["source_trace"][0]["cutoff_at"] == CUTOFF.isoformat()
    assert row["historical_reconstruction"]["window_start"] == DAY.isoformat()


@pytest.mark.parametrize(("start", "end"), [("1999-12-31", "2026-11-12"), ("2026-11-12", "2026-11-13")])
def test_query_outside_contract_raises(start: str, end: str) -> None:
    with pytest.raises(ValueError, match="market query window does not match requested PIT range"):
        project("market", {"facts": {"query_window": {"start": start, "end": end}}})


@pytest.mark.parametrize(("attempt", "basis"), [
    ({"request_executed": False}, "no_market_observations_without_query"),
    ({"request_executed": True}, "failed_request_without_market_observations"),
    ({"request_executed": True, "retained_count": 5}, "date_filtered_provider_series"),
    ({"request_executed": True, "bounded_query_completed": True}, "date_filtered_provider_series"),
])
def test_futures_price_proof_basis(attempt: dict[str, object], basis: str) -> None:
    trace = [{"query_scope": "futures_prices", **attempt}]
    result = project("futures", {"source_trace": trace})
    assert result["historical_reconstruction"]["proof_basis"] == basis


def test_native_capitalization_provenance_has_priority() -> None:
    snapshot = {
        "facts": {
            "market_overview": {"market_cap": 125000000, "security_name": "示例"},
            "_uzi_raw_result": {"data": {}, "field_sources": {"market_cap_raw": "native"}},
        },
        "field_sources": {"market_overview": "direct"},
    }
    original = deepcopy(snapshot)
    result = project("market", snapshot)
    assert result["field_sources"]["market_cap"] == "native"
    assert result["field_sources"]["name"] == "direct"
    assert result["facts"]["_uzi_raw_result"]["data"]["market_cap"] == "1.25亿"
    assert snapshot == original


def test_kline_derived_fields_reference_price_source() -> None:
    result = project("kline", {
        "facts": {"history": {"bars": [{"close": 3}] * 20}},
        "field_sources": {"history": {"provider": "price-history"}},
    })
    assert result["field_sources"]["ma20"] == {
        "provider": "price-history", "origin": "derived", "method": "pinned_uzi_kline_calculation",
        "source_fields": ["history.bars"],
    }


def test_current_only_and_failed_requests_cannot_create_evidence() -> None:
    gap = historical_capability_gap_snapshot(
        query="公告", symbol="600519", snapshot_type="notice", as_of_date=DAY, cutoff_at=CUTOFF,
    )
    assert gap["quality_status"] == "data_gap"
    observed = {"snapshot_type": "market", "facts": {"_uzi_raw_result": {"data": {"price": 1}, "error": "late"}}}
    assert bind_historical_failure(observed, as_of_date=DAY, cutoff_at=CUTOFF) is observed
