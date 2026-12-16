"""Cash reservation and quote sharing for pending paper orders."""

from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from unittest.mock import Mock, call

import pytest

from research_system.api.paper_trading_service import (
    PaperTradingError,
    PaperTradingService,
)


def _orders(root: Path, quotes: Mock, matcher: Mock) -> PaperTradingService:
    calendar = Mock()
    calendar.rule_summary.return_value = {}
    calendar.trading_date.side_effect = lambda now: now.date()
    calendar.next_trading_day.side_effect = lambda d: d + timedelta(days=1)
    quotes.get_live_quote.side_effect = lambda symbol, **kwargs: {
        "symbol": symbol,
        "name": "n",
        "latest_price": "12",
    }
    matcher.match.return_value = Mock(fill_price=None, engine="sim")
    matcher.status.return_value = {"engine": "sim"}
    return PaperTradingService(
        database_path=root / "paper.db",
        market_data=quotes,
        clock=lambda: datetime(2026, 7, 14, 2, 0, tzinfo=UTC),
        matcher=matcher,
        trading_calendar=calendar,
    )


def _limit(service: PaperTradingService, symbol: str, key: str, qty: int) -> None:
    service.place_order(
        tenant_id="t",
        user_id="u",
        symbol=symbol,
        asset_type="stock",
        side="buy",
        quantity=qty,
        order_type="limit",
        limit_price="10",
        client_order_id=key,
    )


def test_fill_can_spend_its_own_reservation_but_new_order_cannot(
    tmp_path: Path,
) -> None:
    quotes = Mock()
    matcher = Mock()
    service = _orders(tmp_path, quotes, matcher)
    service.reset_account(tenant_id="t", user_id="u", initial_cash="10000")
    _limit(service, "600001", "first", 900)
    with pytest.raises(PaperTradingError) as error:
        _limit(service, "600001", "second", 100)
    assert error.value.code == "insufficient_cash"
    matcher.match.return_value.fill_price = Decimal(10)
    result = service.match_open_orders(tenant_id="t", user_id="u")
    assert result["matched_count"] == 1
    assert result["matched"][0]["reserved_cash"] == 0
    assert service.get_account(tenant_id="t", user_id="u")["cash"] == 994.91


def test_symbol_quotes_are_shared_only_within_one_scan(tmp_path: Path) -> None:
    quotes = Mock()
    service = _orders(tmp_path, quotes, Mock())
    _limit(service, "600001", "first", 100)
    _limit(service, "600001", "second", 200)
    quotes.get_live_quote.reset_mock()
    for refresh in (True, False):
        result = service.match_open_orders(tenant_id="t", user_id="u", refresh=refresh)
        assert result["pending_count"] == 2
    assert quotes.get_live_quote.call_args_list == [
        call("600001", refresh=True, asset_type="stock"),
        call("600001", refresh=False, asset_type="stock"),
    ]


def test_unavailable_quote_keeps_that_order_pending(tmp_path: Path) -> None:
    quotes = Mock()
    matcher = Mock()
    service = _orders(tmp_path, quotes, matcher)
    _limit(service, "600001", "first", 100)
    _limit(service, "600002", "second", 200)

    def quote(symbol: str, **kwargs: object) -> dict[str, object]:
        if symbol == "600001":
            raise OSError("no quote")
        return {"symbol": symbol, "latest_price": "9"}

    quotes.get_live_quote.side_effect = quote
    matcher.match.return_value.fill_price = Decimal(9)
    result = service.match_open_orders(tenant_id="t", user_id="u")
    assert result["pending_count"] == len(result["errors"]) == 1
    assert [entry["symbol"] for entry in result["matched"]] == ["600002"]
    orders = service.list_orders(tenant_id="t", user_id="u")
    assert {row["symbol"]: row["status"] for row in orders} == {
        "600001": "pending",
        "600002": "filled",
    }
