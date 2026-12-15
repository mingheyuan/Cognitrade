"""Offline market frames exercise both the old import and the dimension module."""

from datetime import date
from unittest.mock import Mock, patch

import pandas as pd
import pytest

from research_system.adapters.akshare import market
from research_system.adapters.vendors.akshare_market_adapter import AkShareMarketAdapter


def test_legacy_market_export_preserves_bar_history() -> None:
    assert market.AkShareMarketAdapter is AkShareMarketAdapter
    source = Mock(spec=market.MarketSource)
    source.stock_zh_a_daily.return_value = pd.DataFrame(
        [
            {"close": 20.0, "date": date(2026, 1, 5)},
            {"close": 21.0, "date": date(2026, 1, 6)},
        ]
    )
    with patch.object(market, "ak", source):
        history = AkShareMarketAdapter().get_market_snapshot(
            symbol="600001", start_date="20260105", end_date="20260106"
        )
    source.stock_zh_a_daily.assert_called_once_with(
        symbol="sh600001", start_date="20260105", end_date="20260106", adjust=""
    )
    assert history["bar_count"] == 2
    assert history["latest_bar"] == {"close": 21.0, "date": "2026-01-06"}
    assert history["latest_bar"] is not history["bars"][-1]


def test_historical_valuation_excludes_future_expired_and_undated_rows(
    caplog: pytest.LogCaptureFixture,
) -> None:
    source = Mock(spec=market.MarketSource)
    source.stock_individual_info_em.return_value = pd.DataFrame(
        [{"item": "股票简称", "value": "样本"}, {"item": "行业", "value": "当前行业"}]
    )
    source.stock_value_em.return_value = pd.DataFrame(
        [
            {"数据日期": "2025-12-01", "PE(TTM)": 5},
            {"数据日期": "2026-01-03", "PE(TTM)": 7},
            {"数据日期": "2018-01-04", "PE(TTM)": 2},
            {"数据日期": "undated", "PE(TTM)": 3},
        ]
    )
    with (
        patch.object(market, "ak", source),
        patch.object(AkShareMarketAdapter, "_identity_cache", {}),
    ):
        result = AkShareMarketAdapter().get_market_overview(
            symbol="600001", latest_bar={"close": 20}, as_of_date=date(2026, 1, 1)
        )
    assert result["security_name"] == "样本"
    assert result["industry"] is None
    assert result["pe_ttm"] == 5
    assert result["valuation_history"] == [
        {
            "date": "2025-12-01",
            "close": None,
            "market_cap": None,
            "pe_ttm": 5,
            "pb": None,
            "ps": None,
            "peg": None,
        }
    ]
    assert "akshare.valuation_date failed" in caplog.text
    source.stock_zh_a_spot.assert_not_called()
