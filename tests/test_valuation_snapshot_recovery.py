from __future__ import annotations

from datetime import date
from typing import Any

import pytest

from domain_packs.finance_ashare.tools.snapshots.recovery.valuation import (
    recover_valuation_snapshot,
    valuation_has_core,
)

DAY = date(2026, 11, 12)


@pytest.mark.parametrize(("basic", "reason"), [
    ({}, "dependency_0_basic_missing"),
    ({"data": {"price": 0, "pe_ttm": 11}}, "dependency_0_basic_unverified_or_future_dated"),
    ({"data": {"price": 2, "date": "20261113", "pb": 3}}, "dependency_0_basic_unverified_or_future_dated"),
    ({"data": {"price": 1}, "_timeout": True}, "dependency_0_basic_unverified_or_future_dated"),
    ({"data": {"price": 5}}, "dependency_0_basic_missing_pe_and_pb"),
])
def test_historical_valuation_requires_verified_basic(basic: dict[str, Any], reason: str) -> None:
    result = recover_valuation_snapshot(snapshot={}, dependencies={"0_basic": basic}, as_of_date=DAY)
    receipt = result["historical_recovery_receipt"]
    assert isinstance(receipt, dict)
    assert receipt["rejection_reason"] == reason
    assert receipt["accepted_fields"] == []
    assert "facts" not in result


@pytest.mark.parametrize(("ttm", "expected", "basis"), [(7, "7", "ttm"), (None, "9", "dynamic"), (0, "0", "ttm")])
def test_dependency_source_and_precedence(ttm: int | None, expected: str, basis: str) -> None:
    base = {"price": 13, "pe_ttm": ttm, "pe_dynamic": 9, "pb": 2}
    original = {"error": "timeout", "data": {}}
    result = recover_valuation_snapshot(
        snapshot={"symbol": "600519", "facts": {"_uzi_raw_result": original}},
        dependencies={"0_basic": {"data": base, "source": "fixture"}}, as_of_date=DAY,
    )
    facts = result["facts"]
    assert isinstance(facts, dict)
    assert facts["pe"] == expected
    assert facts["pe_basis"] == basis
    assert facts["_uzi_recovery_original_result"] == original
    assert facts["_uzi_raw_result"]["_valuation_source_policy"] == "0_basic_dependency"
    receipt = result["historical_recovery_receipt"]
    assert isinstance(receipt, dict)
    assert receipt["accepted_fields"] == ["pe", "pb", "current_price", "pe_basis"]
    assert receipt["provider_id"] == "dependency.0_basic"


def test_live_valuation_without_dependency_preserves_snapshot() -> None:
    snapshot: dict[str, object] = {"quality_status": "degraded"}
    assert recover_valuation_snapshot(snapshot=snapshot, dependencies=None) is snapshot
    assert not valuation_has_core({"pe": 0, "pb": "--"})
    assert valuation_has_core({"pe_ttm": "12.3"})
