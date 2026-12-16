"""Submission cutoff, reservation release and NAV accounting on an isolated ledger."""

from datetime import UTC, datetime, timedelta
from pathlib import Path
from unittest.mock import Mock

import pytest

from research_system.api.paper_trading_service import PaperTradingService


def _service(path: Path, clock: Mock, market: Mock) -> PaperTradingService:
    cal = Mock()
    cal.localize.side_effect = lambda dt: dt + timedelta(hours=8)
    cal.is_trading_day.return_value = True
    cal.next_trading_day.side_effect = lambda d: d + timedelta(days=1)
    cal.trading_date.side_effect = lambda dt: dt.date()
    cal.rule_summary.return_value = {}
    matcher = Mock()
    matcher.status.return_value = {"engine": "test"}
    market.get_live_quote.return_value = {
        "symbol": "020464",
        "name": "n",
        "unit_nav": "2",
        "latest_price": 3,
    }
    return PaperTradingService(
        database_path=path,
        market_data=market,
        clock=clock,
        trading_calendar=cal,
        matcher=matcher,
    )


def _subscribe(ledger: PaperTradingService, key: str) -> dict[str, object]:
    return ledger.place_order(
        tenant_id="t",
        user_id="u",
        symbol="020464",
        side="buy",
        asset_type="otc_fund",
        amount="1000",
        client_order_id=key,
    )


@pytest.mark.parametrize("second,expected", [(0, "2026-07-15"), (1, "2026-07-16")])
def test_local_subscription_cutoff_and_automatic_confirmation(
    tmp_path: Path, second: int, expected: str
) -> None:
    clock = Mock(return_value=datetime(2026, 7, 14, 7, 0, second, tzinfo=UTC))
    market = Mock()
    ledger = _service(tmp_path / "calendar.db", clock, market)
    order = _subscribe(ledger, "buy")
    assert order["confirm_date"] == expected
    assert order["reserved_cash"] == 1000
    market.get_live_quote.reset_mock()
    assert ledger.settle_pending_otc_orders(tenant_id="t", user_id="u")[
        "pending_order_ids"
    ] == [order["order_id"]]
    market.get_live_quote.assert_not_called()
    clock.return_value = datetime.fromisoformat(expected).replace(tzinfo=UTC)
    result = ledger.settle_pending_otc_orders(tenant_id="t", user_id="u")
    assert result["settled_count"] == 1
    assert result["settled"][0]["shares"] == 499.25
    assert result["settled"][0]["reserved_cash"] == 0


def test_one_nav_per_symbol_and_fifo_partial_redemption(tmp_path: Path) -> None:
    clock = Mock(return_value=datetime(2026, 7, 14, 2, tzinfo=UTC))
    market = Mock()
    ledger = _service(tmp_path / "redeem.db", clock, market)
    _subscribe(ledger, "a")
    _subscribe(ledger, "b")
    market.get_live_quote.reset_mock()
    result = ledger.settle_pending_otc_orders(
        tenant_id="t", user_id="u", force_confirm=True
    )
    assert result["settled_count"] == 2
    market.get_live_quote.assert_called_once_with(
        "020464", refresh=True, asset_type="otc_fund"
    )
    ledger.place_order(
        tenant_id="t",
        user_id="u",
        symbol="020464",
        side="sell",
        asset_type="otc_fund",
        shares="500.125",
        client_order_id="redeem",
    )
    result = ledger.settle_pending_otc_orders(
        tenant_id="t", user_id="u", force_confirm=True
    )
    assert result["settled"][0]["cash_effect"] == 995.25
    with ledger._connection() as db:
        lots = db.execute(
            "SELECT remaining_shares_micros FROM paper_position_lots ORDER BY acquired_at,lot_id"
        )
        assert [r[0] for r in lots] == [0, 498375000]


def test_nav_write_failure_preserves_reservation_and_rolls_back_lot(
    tmp_path: Path,
) -> None:
    clock = Mock(return_value=datetime(2026, 7, 14, 2, tzinfo=UTC))
    ledger = _service(tmp_path / "failure.db", clock, Mock())
    _subscribe(ledger, "a")
    with ledger._connection() as db:
        db.execute("""CREATE TRIGGER interrupt_nav BEFORE UPDATE ON paper_orders
          WHEN NEW.status='filled' BEGIN SELECT RAISE(ABORT,'test interrupted'); END""")
    result = ledger.settle_pending_otc_orders(
        tenant_id="t", user_id="u", force_confirm=True
    )
    assert len(result["errors"]) == 1
    assert result["settled_count"] == 0
    with ledger._connection() as db:
        assert db.execute("SELECT COUNT(*) FROM paper_position_lots").fetchone()[0] == 0
    order = ledger.list_orders(tenant_id="t", user_id="u")[0]
    assert order["reserved_cash"] == 1000
    assert order["status"] == "pending_nav"
