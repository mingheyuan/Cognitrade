from datetime import date
from unittest.mock import Mock, patch

from research_system.adapters.tushare import foreign_equity
from research_system.adapters.tushare.foreign_equity import collect_foreign_dimension
from research_system.adapters.tushare.queries import Rows
from research_system.adapters.vendors import tushare_foreign_equity_adapter as exports
from research_system.adapters.vendors.tushare_dimension_router import DimensionQueries

_DAY = date(2026, 9, 24)


def test_foreign_exports_share_one_implementation() -> None:
    assert exports.classify_foreign_ticker is foreign_equity.classify_foreign_ticker
    assert exports.collect_foreign_dimension is collect_foreign_dimension
    assert exports.fetch_financial_rows is foreign_equity.fetch_financial_rows
    assert exports.is_annual_report is foreign_equity.is_annual_report
    assert exports.load_foreign_snapshot is foreign_equity.load_foreign_snapshot
    assert exports.normalize_report_currency is foreign_equity.normalize_report_currency
    assert exports.parse_foreign_report_day is foreign_equity.parse_foreign_report_day


class _ExternalRows:
    def __init__(self) -> None:
        self.target = _DAY
        self.calls: list[str] = []

    def rows(self, api: str, **params: object) -> Rows:
        self.calls.append(api)
        if api == "us_daily":
            return [{"ts_code": "NVDA", "trade_date": "20260923", "close": 125, "pe": 19}]
        if api == "us_basic":
            raise TimeoutError
        return []


def test_external_provider_can_share_rows_without_budget_or_diagnostics() -> None:
    query = _ExternalRows()
    valuation = collect_foreign_dimension("10_valuation", query, "NVDA", "US")
    basic = collect_foreign_dimension("0_basic", query, "NVDA", "US")
    assert valuation["pe"] == 19
    assert basic["price"] == 125
    assert query.calls == ["us_daily", "us_basic", "us_fina_indicator"]


def test_budgeted_queries_reuse_visible_quotes_only_at_the_same_cutoff() -> None:
    query = DimensionQueries(Mock(timeout=5.0), _DAY)
    provider = _ExternalRows()
    with patch.object(query, "rows", side_effect=provider.rows):
        query.cutoff_at = "2026-09-24T04:00:00+08:00"
        valuation = collect_foreign_dimension("10_valuation", query, "NVDA", "US")
        basic = collect_foreign_dimension("0_basic", query, "NVDA", "US")
        assert valuation["pe"] == 19
        assert basic["price"] == 125
        assert provider.calls.count("us_daily") == 1
        query.cutoff_at = "2026-09-24T03:59:59+08:00"
        assert collect_foreign_dimension("0_basic", query, "NVDA", "US") == {}
    assert query.errors == [{"api": "us_basic", "error_type": "TimeoutError"}]
    assert provider.calls.count("us_daily") == 2
