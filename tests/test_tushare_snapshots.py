"""Compare valuation windows using the provider's actual daily record layout."""

from collections.abc import Callable
from datetime import date
from typing import cast
from unittest.mock import patch

from research_system.adapters.tushare import snapshots
from research_system.adapters.tushare.fundamental import TuShareFundamentalAdapter
from research_system.adapters.tushare.queries import Rows
from research_system.adapters.tushare.session import DimensionQueries, QueryClient
from research_system.adapters.vendors import tushare_dimension_router as router
from tests.test_tushare_dimension_router import DimensionClientStub


def test_industry_observations_have_one_public_implementation() -> None:
    assert router.collect_industry is snapshots.collect_industry


def test_visible_last_daily_revision_and_positive_denominators() -> None:
    # The fixture names the positional SDK method argument api instead of api_name.
    client = cast(Callable[[dict[str, Rows]], QueryClient], DimensionClientStub)
    quotes: Rows = [
        {"trade_date": "20260922", "pe_ttm": -4, "pb": 0},
        {"trade_date": "20260923", "pe_ttm": 10, "pb": 4},
        {"trade_date": "20260924", "pe_ttm": 99, "pb": 30},
        {"trade_date": "20260924", "pe_ttm": 20, "pb": 2},
        {"trade_date": "20260925", "pe_ttm": 100, "pb": 50},
    ]
    query = DimensionQueries(client({"daily_basic": quotes}), date(2026, 9, 24))
    result = snapshots.collect_valuation(query, "002371.SZ")
    assert result["pe_history"] == [10.0, 20.0]
    assert result["percentiles"] == {"pe": 50.0, "pb": 0.0}
    assert [row["pb"] for row in cast(Rows, result["history"])] == [0, 4, 2]


def test_financial_snapshot_is_a_copy_of_provider_facts() -> None:
    facts = {"financial_health": {"coverage": "partial"}}
    target = date(2026, 9, 24)
    with patch.object(
        TuShareFundamentalAdapter,
        "get_fundamental_snapshot",
        return_value={"financial_data": facts},
    ) as fetch:
        result = snapshots.collect_adapter_snapshot(
            "1_financials",
            "002371.SZ",
            "fixture",
            "https://example.invalid",
            10.0,
            "tushare_proxy",
            target,
        )
    fetch.assert_called_once_with(symbol="002371.SZ", as_of_date=target)
    assert result == facts
    assert result is not facts
