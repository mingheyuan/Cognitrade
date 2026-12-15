"""Visibility and revision order for financial and daily statements."""

from datetime import date

from research_system.adapters.tushare import fundamental
from research_system.adapters.tushare.queries import Rows
from research_system.adapters.vendors.tushare_fundamental_adapter import (
    TuShareFundamentalAdapter,
)


def test_original_financial_entry_and_revision_selection() -> None:
    assert TuShareFundamentalAdapter is fundamental.TuShareFundamentalAdapter
    rows: Rows = [
        {"end_date": "20251231", "ann_date": "20260302", "update_flag": "0"},
        {"end_date": "20251231", "ann_date": "20260302", "update_flag": "1", "roe": 8},
        {"end_date": "20251231", "ann_date": "20260302", "update_flag": "1", "roe": 9},
        {"end_date": "20251231", "ann_date": "20260301", "f_ann_date": "20260304"},
        {"end_date": "20251231", "ann_date": "20260303", "report_type": "2"},
        {"end_date": "20250930", "ann_date": "20251030", "report_type": 4.0},
        {"end_date": "20250630"},
    ]
    selected = TuShareFundamentalAdapter.visible_rows(rows, date(2026, 3, 3))
    assert selected == [rows[1], rows[5]]


def test_valuation_uses_trade_day_without_publication_date() -> None:
    rows: Rows = [
        {"trade_date": "20260302", "close": 17},
        {"trade_date": "20260303", "close": 19},
        {"trade_date": "20260303", "close": 18},
        {"trade_date": "20260304", "close": 21},
    ]
    assert TuShareFundamentalAdapter.visible_rows(rows, date(2026, 3, 3), daily=True) == [rows[1], rows[0]]
