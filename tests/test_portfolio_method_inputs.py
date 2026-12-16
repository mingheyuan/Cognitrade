from __future__ import annotations

from copy import deepcopy
from types import SimpleNamespace
from unittest.mock import Mock, patch

import pytest

from domain_packs.finance_ashare.subagents import uzi_392_native_methods as methods


def test_allocation_uses_yuan_then_market_value_then_value() -> None:
    holdings = [
        {"symbol": "  A ", "market_value_yuan": None, "value": 5},
        {"ticker": "B", "market_value": 0, "value": 50},
        {"ticker": "C", "market_value": None, "value": 90},
    ]
    original = deepcopy(holdings)
    library = Mock()
    library.build_portfolio_rebalance.return_value = {"ok": True}
    with patch.object(
        methods, "importlib", SimpleNamespace(import_module=Mock(return_value=library))
    ):
        response = methods.execute_native_method(
            "portfolio_rebalance", [], [], {"portfolio_holdings": holdings}
        )
    assert holdings == original
    rows, targets = library.build_portfolio_rebalance.call_args.args
    assert [h["market_value_yuan"] for h in rows] == [None, 0, 90]
    assert [h["ticker"] for h in rows] == ["A", "B", "C"]
    assert targets is None
    assert response["data_gap"] == [
        "native_defaults_used:portfolio_rebalance.target_allocation"
    ]


@pytest.mark.parametrize(("value", "threshold"), [(None, 5.0), (0, 0.0), ("0.4", 0.4)])
def test_holding_drift_and_default_disclosures(value: object, threshold: float) -> None:
    library = Mock()
    library.build_rebalance.return_value = {"orders": []}
    with patch.object(
        methods, "importlib", SimpleNamespace(import_module=Mock(return_value=library))
    ):
        response = methods.execute_native_method(
            "holding_rebalance",
            [],
            [],
            {"portfolio_holdings": [{"ticker": "A"}], "drift_threshold": value},
        )
    library.build_rebalance.assert_called_once_with([{"ticker": "A"}], None, threshold)
    assert response["data_gap"] == [
        "native_defaults_used:holding_rebalance.weight_normalization",
        "native_defaults_used:holding_rebalance.equal_weight",
        "native_defaults_used:holding_rebalance.fee_schedule",
    ]
    assert response["quality_status"] == "degraded"


def test_missing_returns_retain_order_and_multiplicity() -> None:
    library = Mock()
    library.build_returns_attribution.return_value = {
        "missing_return_tickers": ["B", "A", "B"],
        "error": "missing",
    }
    with patch.object(
        methods, "importlib", SimpleNamespace(import_module=Mock(return_value=library))
    ):
        response = methods.execute_native_method(
            "returns_attribution",
            [],
            [],
            {
                "portfolio_holdings": [{"ticker": "A", "weight": 0}],
                "benchmark_return": 0,
            },
        )
    assert response["data_gap"] == [
        "native_warning:missing_return:B",
        "native_warning:missing_return:A",
        "native_warning:missing_return:B",
        "native_error",
    ]
    assert response["quality_status"] == "data_gap"
