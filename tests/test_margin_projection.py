from datetime import date, datetime, timedelta

from research_system.adapters.akshare.margin import AkShareMarginAdapter
from research_system.adapters.tushare import margin
from research_system.adapters.vendors import akshare_margin_adapter, tushare_margin


def test_original_margin_exports() -> None:
    assert akshare_margin_adapter.AkShareMarginAdapter is AkShareMarginAdapter
    assert tushare_margin.project_margin is margin.project_margin
    assert tushare_margin.GROUP is margin.GROUP


def test_repeated_dates_cannot_make_an_incomplete_calendar_complete() -> None:
    target = date(2026, 9, 24)
    cutoff = datetime(2026, 9, 24, 9, 30, tzinfo=margin.SHANGHAI)
    rows = [{"ts_code": "002371.SZ", "trade_date": "20260923", "rzye": 0}]
    days: list[dict[str, object]] = [
        {"cal_date": (target - timedelta(days=i)).isoformat(), "is_open": 1}
        for i in range(61)
    ]
    partial = margin.project_margin(
        rows, "002371.SZ", target, cutoff, [*days[:-1], days[0]]
    )
    assert "margin_recent" not in partial
    coverage = partial["margin_coverage"]
    assert isinstance(coverage, dict)
    assert coverage["calendar_complete"] is False
    full = margin.project_margin(rows, "002371.SZ", target, cutoff, [*days, days[0]])
    assert "margin_recent" in full
    assert full["margin"] is full["margin_recent"]
