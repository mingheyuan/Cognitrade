"""Exercise both single-stock and market-wide TuShare listing queries."""

from datetime import date, timedelta
from pathlib import Path
from unittest.mock import patch

from research_system.adapters.tushare import lhb
from research_system.adapters.tushare.row_cache import MarketRows
from research_system.adapters.vendors import tushare_signal_adapter


class DailySource:
    def __init__(self) -> None:
        self.target = date(2026, 3, 3)
        self.calls: list[tuple[str, dict[str, str]]] = []
        self.deadline = 22.0

    def rows(self, api: str, **params: str) -> MarketRows:
        self.calls.append((api, params))
        if api == "trade_cal":
            return [
                {
                    "cal_date": (self.target - timedelta(days=i)).strftime("%Y%m%d"),
                    "is_open": int(i == 0),
                }
                for i in range(30)
            ]
        return []


def test_row_only_source_uses_per_stock_requests(tmp_path: Path) -> None:
    assert tushare_signal_adapter.collect_lhb is lhb.collect_lhb
    assert tushare_signal_adapter.TuShareLHBAdapter is lhb.TuShareLHBAdapter
    source = DailySource()
    with patch.object(lhb, "_lhb_disk_cache_dir", return_value=tmp_path) as cache:
        result = lhb.collect_lhb(source, "000001.SZ")
    cache.assert_not_called()
    assert source.calls[1] == (
        "top_list",
        {"ts_code": "000001.SZ", "trade_date": "20260303"},
    )
    assert result["observation_status"] == "verified_empty"


def test_adapter_queries_market_once_and_preserves_deadline(tmp_path: Path) -> None:
    source = DailySource()
    with (
        patch.object(lhb, "_lhb_disk_cache_dir", return_value=tmp_path),
        patch.object(lhb, "create_tushare_client"),
        patch(
            "research_system.adapters.vendors.tushare_dimension_router.DimensionQueries",
            return_value=source,
        ),
        patch("research_system.adapters.tushare.lhb.time.monotonic", return_value=100.0),
    ):
        adapter = lhb.TuShareLHBAdapter("fixture")
        adapter.get_lhb_snapshot(symbol="000001", as_of_date=source.target)
        adapter.get_lhb_snapshot(symbol="000002", as_of_date=source.target)
    assert source.deadline == 155.0
    assert [params for api, params in source.calls if api == "top_list"] == [
        {"trade_date": "20260303"}
    ]
