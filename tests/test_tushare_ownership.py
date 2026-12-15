"""Keep the stock-level and per-adapter disclosure selectors aligned."""

from datetime import date
from typing import cast
from unittest.mock import patch

from research_system.adapters.tushare import capital_flow, ownership, session
from research_system.adapters.tushare.queries import Rows
from research_system.adapters.vendors import tushare_dimension_router as router


class _Source:
    def __init__(self, tables: dict[str, Rows]) -> None:
        self.tables = tables

    def query(self, api_name: str, **params: object) -> Rows:
        return self.tables.get(api_name, [])


def test_priority_router_shares_collectors() -> None:
    assert router.collect_governance is ownership.collect_governance
    assert router.collect_fund_holders is ownership.collect_fund_holders
    assert router.collect_capital_flow is capital_flow.collect_capital_flow


def test_executive_totals_ignore_duplicate_and_future_disclosures() -> None:
    buy = {"ann_date": "20260821", "holder_type": "G", "in_de": "IN", "change_vol": 100}
    changes: Rows = [
        buy,
        dict(buy),
        {**buy, "holder_type": "P"},
        {**buy, "ann_date": "20261001"},
        {**buy, "in_de": "DE", "change_vol": 25},
    ]
    query = session.DimensionQueries(
        _Source({"stk_holdertrade": changes}), date(2026, 9, 24)
    )
    with patch.object(session, "frame_records", side_effect=lambda rows: rows):
        data = ownership.collect_governance(query, "002371.SZ", True)
    evidence = cast(dict[str, object], data["insider_trades_coverage"])
    assert evidence["total_holder_trades_count"] == 3
    assert evidence["executive_trades_count"] == 2
    assert evidence["net_direction"] == "net_buy"
    assert (evidence["executive_in_vol"], evidence["executive_de_vol"]) == (100, 25)


def test_incomplete_order_components_do_not_fill_the_flow_series() -> None:
    row = {
        "trade_date": "20260923",
        "buy_lg_amount": 5,
        "buy_elg_amount": 2,
        "sell_lg_amount": 3,
        "sell_elg_amount": 1,
    }
    flows: Rows = [row, {**row, "trade_date": "20260924", "buy_lg_amount": None}]
    query = session.DimensionQueries(_Source({"moneyflow": flows}), date(2026, 9, 24))
    with patch.object(session, "frame_records", side_effect=lambda rows: rows):
        data = capital_flow.collect_capital_flow(query, "002371.SZ")
    records = cast(Rows, data["recent_flows"])
    assert [(r["date"], r["main_net_inflow"]) for r in records] == [
        ("2026-09-23", 30000)
    ]
