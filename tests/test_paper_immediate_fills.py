"""Atomic simulated fills and idempotency across the external quote window."""

import sqlite3
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from unittest.mock import Mock

import pytest

from research_system.api.paper_trading_service import (
    PaperTradingError,
    PaperTradingService,
)


def _ledger(
    path: Path, clock: Mock, quotes: Mock, matcher: Mock
) -> PaperTradingService:
    calendar = Mock()
    calendar.rule_summary.return_value = {}
    calendar.trading_date.side_effect = lambda t: t.date()
    calendar.next_trading_day.side_effect = lambda d: d + timedelta(days=1)
    quotes.get_live_quote.return_value = {
        "symbol": "600001",
        "name": "n",
        "latest_price": 10,
    }
    matcher.status.return_value = {"engine": "sim"}
    matcher.match.return_value = Mock(fill_price=Decimal(10), engine="sim")
    return PaperTradingService(
        database_path=path,
        market_data=quotes,
        clock=clock,
        matcher=matcher,
        trading_calendar=calendar,
    )


def _buy(service: PaperTradingService) -> dict[str, object]:
    return service.place_order(
        tenant_id="t",
        user_id="u",
        symbol="600001",
        asset_type="stock",
        side="buy",
        quantity=100,
        client_order_id="buy",
    )


def test_competing_fill_is_replayed_before_a_second_debit(tmp_path: Path) -> None:
    quotes = Mock()
    service = _ledger(
        tmp_path / "orders.db",
        Mock(return_value=datetime(2026, 7, 14, tzinfo=UTC)),
        quotes,
        Mock(),
    )
    committed: list[dict[str, object]] = []

    def competing(*args: object, **kwargs: object) -> object:
        quotes.get_live_quote.side_effect = None
        committed.append(_buy(service))
        return quotes.get_live_quote.return_value

    quotes.get_live_quote.side_effect = competing
    replay = _buy(service)
    assert replay["idempotent_replay"] is True
    assert replay["order_id"] == committed[0]["order_id"]
    assert service.count_orders(tenant_id="t", user_id="u") == 1
    assert service.get_account(tenant_id="t", user_id="u")["cash"] == 998994.99
    quotes.get_live_quote.side_effect = OSError("unavailable")
    assert _buy(service) == replay
    assert quotes.get_live_quote.call_count == 2


def test_rejected_lot_rolls_back_order_and_cash(tmp_path: Path) -> None:
    service = _ledger(
        tmp_path / "orders.db",
        Mock(return_value=datetime(2026, 7, 14, tzinfo=UTC)),
        Mock(),
        Mock(),
    )
    before = service.get_account(tenant_id="t", user_id="u")
    with service._connection() as conn:
        conn.execute("""CREATE TRIGGER fail_lot BEFORE INSERT ON paper_position_lots
            BEGIN SELECT RAISE(ABORT, 'lot unavailable'); END""")
    with pytest.raises(sqlite3.IntegrityError, match="lot unavailable"):
        _buy(service)
    assert service.count_orders(tenant_id="t", user_id="u") == 0
    assert service.get_account(tenant_id="t", user_id="u") == before


def test_fifo_partial_sale_and_next_session_availability(tmp_path: Path) -> None:
    clock = Mock(return_value=datetime(2026, 7, 14, tzinfo=UTC))
    matcher = Mock()
    service = _ledger(tmp_path / "orders.db", clock, Mock(), matcher)
    _buy(service)
    clock.return_value += timedelta(days=1)
    matcher.match.return_value.fill_price = Decimal(11)
    service.place_order(
        tenant_id="t",
        user_id="u",
        symbol="600001",
        asset_type="stock",
        side="buy",
        quantity=200,
        client_order_id="second",
    )

    def sell() -> dict[str, object]:
        return service.place_order(
            tenant_id="t",
            user_id="u",
            symbol="600001",
            asset_type="stock",
            side="sell",
            quantity=150,
            execution_profile={"board_lot": 1},
            client_order_id="out",
        )

    with pytest.raises(PaperTradingError) as unavailable:
        sell()
    assert unavailable.value.code == "insufficient_position"
    clock.return_value += timedelta(days=1)
    matcher.match.return_value.fill_price = Decimal(12)
    assert sell()["realized_pnl"] == 237.81
    with service._connection() as conn:
        rows = conn.execute(
            "SELECT remaining_quantity,remaining_shares_micros FROM paper_position_lots ORDER BY acquired_at"
        )
        assert list(map(tuple, rows)) == [(0, 0), (150, 150000000)]
