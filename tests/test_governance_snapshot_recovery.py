from __future__ import annotations

from copy import deepcopy
from datetime import date
from typing import Any

from domain_packs.finance_ashare.tools.snapshots.recovery.governance import (
    recover_governance_snapshot,
)
from research_system.adapters.vendors.controller_pledge import derive_controller_pledge


def _ratio(name: str, amount: int) -> dict[str, Any]:
    return derive_controller_pledge(
        [{"ts_code": "600519.SH", "act_name": name}],
        [
            {
                "ts_code": "600519.SH",
                "holder_name": name,
                "ann_date": "20260909",
                "start_date": "20260901",
                "holding_amount": 100,
                "pledged_amount": amount,
            }
        ],
        ticker="600519.SH",
        cutoff=date(2026, 11, 12),
    )


def test_verified_native_ratio_protects_identity_but_allows_unrelated_fields() -> None:
    current = _ratio("甲", 25)
    snapshot = {"facts": {"_uzi_raw_result": {"data": current}}}
    before = deepcopy(snapshot)
    result: dict[str, Any] = recover_governance_snapshot(
        snapshot=snapshot,
        recovery={"facts": {**_ratio("乙", 10), "info": {"industry": "酒类"}}},
    )
    facts = result["facts"]
    assert facts["_uzi_raw_result"]["data"] == current
    assert facts["company_info"] == {"industry": "酒类"}
    assert "actual_controller" not in facts
    assert "pledge" not in facts
    assert snapshot == before


def test_legacy_company_statistics_are_kept_out_of_controller_fields() -> None:
    pledge = {"质押比例": 40}
    result: dict[str, Any] = recover_governance_snapshot(
        snapshot={},
        recovery={"facts": {"pledges": [pledge], "actual_controller": "甲"}},
    )
    assert result["facts"]["company_pledge_statistics"] == [pledge]
    assert "pledge" not in result["facts"]
    assert "actual_controller" not in result["facts"]


def test_empty_governance_only_extends_trace() -> None:
    result = recover_governance_snapshot(
        snapshot={"source_trace": ["first"]},
        recovery={"source_trace": ["second"]},
    )
    assert result == {"source_trace": ["first", "second"]}
