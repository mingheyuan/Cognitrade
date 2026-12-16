"""Boundaries for historical holdings, immutable evidence and preflight."""

from copy import deepcopy
from datetime import date, timedelta
from unittest.mock import Mock

import pytest

from research_system.api.fund_holding_report_service import FundHoldingReportService
from research_system.market_data import ReportInputError


@pytest.mark.parametrize(
    ("age", "staleness"),
    [
        (120, "current"),
        (121, "warning"),
        (180, "warning"),
        (181, "confirmation_required"),
    ],
)
def test_age_of_disclosure_and_lookthrough_symbols(age: int, staleness: str) -> None:
    asof = date(2026, 9, 30)
    data = {
        "disclosure_date": (asof - timedelta(days=age)).isoformat(),
        "holdings": [
            {"symbol": "600000.SH", "code": "600000", "disclosed_weight_pct": 6.4}
        ],
        "availability_at": "2026-08-02",
        "cutoff_at": "2026-09-29",
    }
    original = deepcopy(data)
    inputs = Mock(has_fund_report_lineage=True)
    inputs.resolve_fund_report_parent.return_value = {
        "payload": data,
        "fund_bundle_id": "b",
        "bundle_manifest_hash": "h",
        "snapshot_id": "s",
    }
    service = object.__new__(FundHoldingReportService)
    service.run_service = Mock(report_input_service=inputs)
    result = service.resolve_fund_input(fund_code="020464", as_of_date=asof)
    assert result is not None
    frozen = result["frozen"]
    assert frozen["stale_level"] == staleness == result["fund_payload"]["stale_level"]
    assert frozen["disclosure_age_days"] == age
    first = frozen["holdings"][0]
    assert (
        first["symbol"],
        first["canonical_symbol"],
        first["target_security_weight_pct"],
    ) == ("600000", "600000.SH", 6.4)
    assert data == original


def test_legacy_preflight_is_projected_without_changing_recorded_decision() -> None:
    service = object.__new__(FundHoldingReportService)
    recorded = {"symbol": "600000.SH", "can_start_analysis": False}
    state = {"_report_data_manifest": {"input_preflight": {"stocks": [recorded]}}}
    before = deepcopy(state)
    preflight = service._holding_input_preflight(state, "600000")
    assert preflight is not None
    assert preflight["can_start_analysis"] is True
    assert preflight["input_blockers"] == []
    assert state == before
    assert service._holding_input_preflight(state, "000001") is None


def test_source_order_and_weight_tolerance() -> None:
    holdings = [
        {"supported": True, "symbol": f"{600000 + i}.SH", "fund_weight_pct": 2.0}
        for i in range(10)
    ]
    items = [{"symbol": str(600000 + i), "weight": "2.000000009"} for i in range(10)]
    check = FundHoldingReportService._assert_source_matches_fund_manifest
    check({"holdings": holdings}, {"items": items})
    with pytest.raises(ReportInputError) as order:
        check({"holdings": holdings}, {"items": items[::-1]})
    assert order.value.code == "fund_holding_portfolio_mismatch"
    items[0]["weight"] = "2.000000011"
    with pytest.raises(ReportInputError) as weight:
        check({"holdings": holdings}, {"items": items})
    assert weight.value.code == "fund_holding_weight_mismatch"
