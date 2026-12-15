from __future__ import annotations

from copy import deepcopy
from datetime import UTC, date, datetime
from typing import get_type_hints

import pytest

from domain_packs.finance_ashare.tools.snapshots.recovery import (
    RecoveryReceipt,
    build_recovery_receipt,
    find_future_dated_paths,
    merge_recovered_fields,
    parse_recovery_date,
    reject_historical_recovery,
    replace_failed_result,
)

DAY = date(2026, 11, 12)


@pytest.mark.parametrize(("raw", "expected"), [
    ("20261112T1500", DAY), (" 2026-11-12 15:30 ", DAY),
    (datetime(2026, 11, 12, 23, 30, tzinfo=UTC), DAY), (DAY, DAY),
    ("2026-02-31", None), ("20260231", None), ("—", None), (None, None),
])
def test_recovery_date_parsing(raw: object, expected: date | None) -> None:
    assert parse_recovery_date(raw) == expected


def test_future_dates_are_reported_with_nested_paths_in_order() -> None:
    raw = {"bars": [{"trade_date": "20261112"}, {"date": "20261113"}],
           "source": {"published_at": "2026-11-14T08:00:00"}, "description": "20261115"}
    assert find_future_dated_paths(raw, DAY) == [
        "bars[1].date=2026-11-13", "source.published_at=2026-11-14"
    ]


def test_rejected_proof_stays_out_of_failure_facts() -> None:
    assert get_type_hints(build_recovery_receipt)["return"] is RecoveryReceipt
    failure = {"facts": {"_uzi_raw_result": {"_timeout": True}}}
    dropped = [{"path": "data.price", "reason": "unverified"}]
    result = reject_historical_recovery(
        failure, dimension="0_basic", as_of_date=DAY, rejection_reason="future_date",
        recovery={"source": {"source_id": "prices"}}, dropped_fields=dropped,
    )
    assert result["facts"] == failure["facts"]
    assert result["historical_recovery_receipt"] == {
        "policy_version": "pit_recovery_whitelist_v1", "status": "rejected", "dimension": "0_basic",
        "as_of_date": DAY.isoformat(), "accepted_fields": [], "dropped_fields": dropped,
        "rejection_reason": "future_date",
    }
    assert "historical_recovery_receipt" not in failure


def test_recovery_updates_only_changed_fields_and_keeps_verified_zero() -> None:
    snapshot = {"facts": {"ratios": {"pe": 0, "pb": None}, "history": [{"value": 2}]},
                "field_sources": {"history": "first"}}
    original = deepcopy(snapshot)
    result = merge_recovered_fields(
        snapshot, recovery={"source": {"provider_id": "second"}},
        projected={"ratios": {"pe": 17, "pb": 1}, "history": [], "seats": []},
        partial_reason="missing", allowed_empty_fields={"seats"},
    )
    assert result["field_sources"] == {"history": "first", "ratios": "second", "seats": "second"}
    assert result["facts"] == {"ratios": {"pe": 0, "pb": 1}, "history": [{"value": 2}],
                               "seats": [], "availability": "available", "_recovery_reason": "missing"}
    assert snapshot == original


def test_successful_recovery_retains_original_timeout() -> None:
    raw = {"_timeout": True, "error": "expired", "data": {}}
    result = replace_failed_result(
        {"facts": {"_uzi_raw_result": raw}}, symbol="600519", recovered_data={"price": 7},
        recovery_source={"provider_id": "second"}, recovery_provider_id="second",
    )
    assert result["facts"] == {
        "_uzi_raw_result": {"ticker": "600519", "data": {"price": 7}, "source": "second",
                            "_source": {"provider_id": "second"}, "fallback": True},
        "_uzi_recovery_original_result": raw,
    }
