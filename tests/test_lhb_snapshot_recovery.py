from __future__ import annotations

from datetime import date
from typing import Any

import pytest

from domain_packs.finance_ashare.tools.snapshots.recovery.lhb import (
    recover_lhb_snapshot,
)

DAY = date(2026, 11, 12)


def _recover_seats(facts: dict[str, Any], day: date | None) -> dict[str, Any]:
    return recover_lhb_snapshot(
        snapshot={"facts": {"_uzi_raw_result": {"_timeout": True}, "lhb_count_30d": 7}},
        symbol="600519",
        recovery={"facts": facts, "source": {"source_id": "seats"}},
        as_of_date=day,
    )


@pytest.mark.parametrize(
    ("facts", "reason"),
    [
        ({"availability": "data_gap"}, "recovery_unavailable"),
        (
            {"availability": "available", "lhb_statistics": [{"count": 3}]},
            "lhb_statistics_live_only",
        ),
        (
            {"availability": "available", "buy_detail": [{"date": "20261113"}]},
            "future_dated_field:buy_detail[0].date=2026-11-13",
        ),
    ],
)
def test_historical_seats_reject_unverified_inputs(
    facts: dict[str, Any], reason: str
) -> None:
    result = _recover_seats(facts, DAY)
    receipt = result["historical_recovery_receipt"]
    assert receipt["rejection_reason"] == reason
    assert receipt["accepted_fields"] == []
    assert result["facts"]["_uzi_raw_result"] == {"_timeout": True}


def test_historical_seats_preserve_order_and_override_verified_count() -> None:
    buy = {"seat": "A", "date": "20261111"}
    sell = {"seat": "B", "date": "20261112"}
    result = _recover_seats(
        {
            "availability": "available",
            "observation_status": "verified_non_empty",
            "lhb_count_30d": 2,
            "buy_detail": [buy],
            "sell_detail": [sell],
        },
        DAY,
    )
    facts = result["facts"]
    assert facts["lhb_count_30d"] == 2
    assert facts["lhb_records"] == [buy, sell]
    assert facts["_uzi_raw_result"]["data"]["lhb_records"] == [buy, sell]
    assert facts["_uzi_recovery_original_result"] == {"_timeout": True}
    assert result["historical_recovery_receipt"]["provider_id"] == "seats"


def test_live_summary_does_not_replace_listing_records() -> None:
    records = [{"date": "20261111", "seat": "A"}]
    totals = [{"count": 5}]
    result = _recover_seats(
        {
            "availability": "available",
            "lhb_records": records,
            "buy_detail": [{"seat": "B"}],
            "lhb_statistics": totals,
        },
        None,
    )
    assert result["facts"]["lhb_records"] == records
    assert result["facts"]["lhb_statistics"] == totals
    assert "historical_recovery_receipt" not in result


def test_verified_empty_requires_complete_date_and_seat_queries() -> None:
    facts: dict[str, Any] = {
        "availability": "available",
        "observation_status": "verified_empty",
        "lhb_count_30d": 0,
        "matched_youzi": [],
        "lhb_records": [],
    }
    assert "lhb_records" not in _recover_seats(facts, DAY)["facts"]
    facts["lhb_query_coverage"] = {
        "start": "2026-10-14",
        "end": "2026-11-12",
        "date_query_complete": True,
        "seat_queries_complete": True,
    }
    recovered = _recover_seats(facts, DAY)
    assert recovered["facts"]["lhb_records"] == []
    assert recovered["facts"]["matched_youzi"] == []
