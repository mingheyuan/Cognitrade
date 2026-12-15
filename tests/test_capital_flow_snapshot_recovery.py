from __future__ import annotations

from datetime import date
from typing import Any

import pytest

from domain_packs.finance_ashare.tools.snapshots.recovery.capital_flow import (
    recover_capital_flow_snapshot,
)

DAY = date(2026, 11, 12)


@pytest.mark.parametrize(
    ("inputs", "reason"),
    [
        ({}, "missing_historical_query_window"),
        ({"query_window": {"end": "20261113"}}, "query_window_end_invalid_or_future"),
        ({"query_window": {"end": "bad"}}, "query_window_end_invalid_or_future"),
        (
            {"source_mode": "quote_snapshot_fallback"},
            "quote_snapshot_fallback_not_pit_safe",
        ),
        (
            {"recent_flows": [{"date": "20261113"}]},
            "future_dated_field:recent_flows[0].date=2026-11-13",
        ),
    ],
)
def test_capital_window_is_checked_before_merge(
    inputs: dict[str, Any], reason: str
) -> None:
    result: dict[str, Any] = recover_capital_flow_snapshot(
        snapshot={},
        symbol="600519",
        as_of_date=DAY,
        recovery={
            "facts": {"availability": "available", **inputs},
            "source": {"source_id": "official"},
        },
    )
    receipt = result["historical_recovery_receipt"]
    assert receipt["rejection_reason"] == reason
    assert receipt["provider_id"] == "official"
    assert "facts" not in result


@pytest.mark.parametrize("has_native", [False, True])
def test_flow_recovery_preserves_source_and_skipped_envelope(has_native: bool) -> None:
    raw = {"data": {"northbound": 5}} if has_native else {"error": "skipped"}
    result: dict[str, Any] = recover_capital_flow_snapshot(
        snapshot={
            "facts": {"_uzi_raw_result": raw},
            "source": {"provider_id": "original"},
            "field_sources": {"price": "original"},
        },
        symbol="600519",
        as_of_date=DAY,
        recovery={
            "facts": {
                "availability": "available",
                "main_5d": 7,
                "query_window": {"end": "20261112"},
                "extra": 1,
            },
            "source": {"provider_id": "recovered"},
            "field_sources": {"main_5d.source": "direct", "extra": "ignored"},
        },
    )
    facts = result["facts"]
    assert result["degraded"] is not has_native
    assert result["field_sources"] == {
        "price": "original",
        "main_5d": "recovered",
        "main_5d.source": "direct",
        "query_window": "recovered",
    }
    assert "extra" not in facts
    assert result["historical_recovery_receipt"]["accepted_fields"] == [
        "main_5d",
        "query_window",
    ]
    if has_native:
        assert result["source"]["provider_id"] == "original"
        assert facts["_uzi_raw_result"] == raw
        assert "_uzi_recovery_original_result" not in facts
    else:
        assert result["source"]["provider_id"] == "recovered"
        assert facts["_uzi_recovery_original_result"] == raw
        assert facts["_uzi_raw_result"]["data"]["main_5d"] == 7


def test_failed_live_flow_preserves_literal_source_traces() -> None:
    result = recover_capital_flow_snapshot(
        snapshot={"source_trace": ["a"]},
        symbol="600519",
        as_of_date=None,
        recovery={
            "source": {"provider_id": "b"},
            "facts": {"availability": "data_gap"},
        },
    )
    assert result == {"source_trace": ["a"]}
