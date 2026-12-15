from __future__ import annotations

from datetime import UTC, date, datetime
from unittest.mock import Mock

import pytest

from domain_packs.finance_ashare.tools.snapshots.recovery import ProviderRecovery


def test_missing_symbol_preserves_live_result_but_rejects_historical_recovery() -> None:
    load, project = Mock(), Mock()
    recover = ProviderRecovery("2_kline", "kline_history_fallback", load, project)
    original: dict[str, object] = {"facts": {"price": 3}}
    assert (
        recover(snapshot=original, query="stock", symbol=None, provider_registry=None)
        is original
    )
    historical = recover(
        snapshot=original,
        query="stock",
        symbol=None,
        provider_registry=None,
        as_of_date=date(2026, 11, 9),
    )
    assert "historical_recovery_receipt" not in original
    receipt = historical["historical_recovery_receipt"]
    assert isinstance(receipt, dict)
    assert receipt["dimension"] == "2_kline"
    assert receipt["rejection_reason"] == "missing_symbol"
    load.assert_not_called()
    project.assert_not_called()


@pytest.mark.parametrize(
    ("dimension", "source"),
    [
        ("2_kline", "kline_history_fallback"),
        ("0_basic", "market_fallback"),
        ("12_capital_flow", "capital_flow_fallback"),
        ("16_lhb", "lhb_fallback"),
    ],
)
def test_timed_out_recovery_records_source_and_historical_rejection(
    dimension: str, source: str
) -> None:
    load = Mock(return_value=(None, "RecoveryTimeout"))
    project = Mock()
    recover = ProviderRecovery(dimension, source, load, project)
    day = date(2026, 11, 9)
    cutoff = datetime(2026, 11, 9, 8, tzinfo=UTC)
    result = recover(
        snapshot={"facts": {}},
        query="fixture",
        symbol="600000",
        provider_registry=None,
        as_of_date=day,
        cutoff_at=cutoff,
    )
    load.assert_called_once_with("fixture", "600000", None, day, cutoff)
    project.assert_not_called()
    trace = result["source_trace"]
    assert isinstance(trace, list)
    assert trace[-1]["provider_id"] == source
    assert trace[-1]["error_type"] == "RecoveryTimeout"
    receipt = result["historical_recovery_receipt"]
    assert isinstance(receipt, dict)
    assert receipt["dimension"] == dimension
    assert receipt["rejection_reason"] == "RecoveryTimeout"


def test_success_projects_the_bound_source_without_changing_raw_input() -> None:
    original: dict[str, object] = {"facts": {"_uzi_raw_result": {"data": {}}}}
    source = {"facts": {"latest_bar": {"close": 12.50}}}
    project = Mock(return_value={"status": "recovered"})
    recover = ProviderRecovery(
        "0_basic", "market_fallback", Mock(return_value=(source, None)), project
    )
    result = recover(
        snapshot=original, query="stock", symbol="600000", provider_registry=None
    )
    assert result == {"status": "recovered"}
    project.assert_called_once_with(
        snapshot=original, symbol="600000", recovery=source, as_of_date=None
    )
    assert original == {"facts": {"_uzi_raw_result": {"data": {}}}}
