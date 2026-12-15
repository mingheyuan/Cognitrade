"""Shared commodity tables retain source identity, request history and failure isolation."""

from concurrent.futures import ThreadPoolExecutor
from datetime import date
from threading import Event
from unittest.mock import Mock, patch

import pytest

from research_system.adapters.tushare import commodity
from research_system.adapters.tushare.client import create_tushare_client
from research_system.adapters.vendors import tushare_commodity_adapter as legacy
from research_system.adapters.vendors.tushare_dimension_router import DimensionQueries


def test_legacy_commodity_entry_points_are_shared() -> None:
    assert legacy.fetch_weekly_inventory is commodity.fetch_weekly_inventory
    assert legacy.collect_commodity_dimension is commodity.collect_commodity_dimension
    assert legacy.collect_trap_inputs is commodity.collect_trap_inputs
    assert legacy.clear_commodity_price_cache is commodity.clear_commodity_price_cache


@pytest.mark.parametrize("failed", [False, True])
def test_waiter_reuses_only_successful_tables(failed: bool) -> None:
    started, waiting = Event(), Event()

    class TableEvent(Event):
        def wait(self, timeout: float | None = None) -> bool:
            waiting.set()
            return super().wait(timeout)

    client = create_tushare_client(
        "fixture", endpoint="https://fixture.invalid", source_id="commodity_fixture"
    )
    first, second = (DimensionQueries(client, date(2026, 9, 24)) for _ in range(2))
    frame = Mock(empty=False)
    frame.to_dict.return_value = [
        {
            "ts_code": "CU",
            "exchange": "SHFE",
            "trade_date": "20260923",
            "warehouse": "总计",
            "cur_total": 110,
            "cur_futures": 75,
            "unit": "吨",
        }
    ]

    def response(*args: object, **kwargs: object) -> Mock:
        if not started.is_set():
            started.set()
            assert waiting.wait(5)
            if failed:
                raise TimeoutError("fixture")
        return frame

    commodity.clear_commodity_price_cache()
    try:
        with (
            patch.object(commodity, "Event", TableEvent),
            patch.object(client, "query", side_effect=response) as fetch,
            ThreadPoolExecutor(max_workers=2) as pool,
        ):
            owner = pool.submit(commodity.fetch_weekly_inventory, first, "CU", "SHF")
            assert started.wait(5)
            waiter = pool.submit(commodity.fetch_weekly_inventory, second, "CU", "SHF")
            a, b = owner.result(timeout=10), waiter.result(timeout=10)
        assert fetch.call_count == (2 if failed else 1)
        assert first.interfaces == second.interfaces == ["fut_inv_weekly"]
        assert len(second.queries) == 1
        assert bool(b)
        if failed:
            assert a == {}
            assert first.errors
        else:
            assert a == b
            assert first.queries == second.queries
            assert first.queries[0] is not second.queries[0]
    finally:
        commodity.clear_commodity_price_cache()
