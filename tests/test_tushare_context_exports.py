from datetime import date
from typing import cast

from research_system.adapters.tushare.context import collect_context_dimension
from research_system.adapters.tushare.queries import Rows
from research_system.adapters.vendors import tushare_context_adapter as exports


class _Peers:
    def __init__(self) -> None:
        self.target = date(2026, 9, 24)
        self.errors: list[dict[str, str]] = []
        self.queries: Rows = []
        self.lookups: list[object] = []

    def rows(self, api: str, **params: object) -> Rows:
        if api == "index_member_all":
            if params["is_new"] == "Y":
                return [
                    {
                        "ts_code": "000001.SZ",
                        "in_date": "20250924",
                        "out_date": "20260924",
                        "l3_code": "A",
                    }
                ]
            return [
                {"ts_code": "002371.SZ", "in_date": "20251001", "l3_code": "A"},
                {"ts_code": "600000.SH", "in_date": "20260924", "l3_code": "A"},
            ]
        if api == "daily_basic":
            if "ts_code" in params:
                return [
                    {"ts_code": "002371.SZ", "trade_date": "20260923", "total_mv": 30}
                ]
            return [
                {"ts_code": "000001.SZ", "trade_date": "20260923", "total_mv": 50},
                {"ts_code": "600000.SH", "trade_date": "20260923", "total_mv": 40},
                {"ts_code": "600000.SH", "trade_date": "20260924", "total_mv": 80},
            ]
        if api == "namechange":
            self.lookups.append(params["ts_code"])
        return []


def test_context_entry_is_shared() -> None:
    assert exports.collect_context_dimension is collect_context_dimension


def test_peer_window_includes_entry_and_excludes_exit_on_the_cutoff_day() -> None:
    query = _Peers()
    output = collect_context_dimension("4_peers", query, "002371.SZ", historical=True)
    peers = cast(Rows, output["peers"])
    assert [item["symbol"] for item in peers] == ["600000.SH"]
    assert peers[0]["observed_at"] == "2026-09-23"
    assert peers[0]["market_cap"] == 400000
    assert query.lookups == ["002371.SZ", "600000.SH"]
