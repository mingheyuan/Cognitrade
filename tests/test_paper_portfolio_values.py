"""Portfolio values for partial reservations, stale quotes and sparse snapshots."""

from datetime import UTC, datetime, timedelta
from pathlib import Path
from unittest.mock import Mock

import pytest

from research_system.api.paper_trading_service import PaperTradingService

_NOW = datetime(2026, 7, 16, 2, 0, tzinfo=UTC)


def _service(root: Path, quotes: Mock, clock: Mock) -> PaperTradingService:
    matcher = Mock()
    matcher.status.return_value = {"engine": "sim"}
    calendar = Mock()
    calendar.rule_summary.return_value = {}
    calendar.trading_date.return_value = _NOW.date()
    return PaperTradingService(
        database_path=root / "paper.db",
        market_data=quotes,
        clock=clock,
        trading_calendar=calendar,
        matcher=matcher,
    )


def _seed(service: PaperTradingService, asset: str, shares: int | None) -> None:
    account = service.get_account(user_id="u", tenant_id="t")["account_id"]
    with service._connection() as db:
        db.execute(
            """
            INSERT INTO paper_orders(
              order_id,account_id,client_order_id,symbol,security_name,side,quantity,quote_price_micros,fill_price_micros,
              gross_amount_cents,commission_cents,transfer_fee_cents,stamp_duty_cents,total_fees_cents,cash_effect_cents,status,created_at,asset_type)
            VALUES ('b',?,'b','s','n','buy',200,10000000,10000000,200000,0,0,0,0,-200000,'filled','2026-07-10',?)
        """,
            (account, asset),
        )
        db.execute(
            """
            INSERT INTO paper_position_lots (
              lot_id,account_id,source_order_id,symbol,security_name,original_quantity,remaining_quantity,unit_cost_micros,
              acquired_at,available_date,updated_at,asset_type,original_shares_micros,remaining_shares_micros)
            VALUES ('l',?,'b','s','n',200,200,10000000,'2026-07-10','2026-07-13','2026-07-10',?,?,?)
        """,
            (account, asset, shares, shares),
        )
        db.execute(
            """
            INSERT INTO paper_orders(
              order_id,account_id,client_order_id,symbol,security_name,side,quantity,quote_price_micros,fill_price_micros,
              gross_amount_cents,commission_cents,transfer_fee_cents,stamp_duty_cents,total_fees_cents,cash_effect_cents,status,created_at,asset_type,
              reserved_quantity,reserved_shares_micros)
            VALUES ('s',?,'s','s','n','sell',100,0,0,0,0,0,0,0,0,?,'2026-07-16',?,100,100000000)
        """,
            (account, "pending_nav" if asset == "otc_fund" else "pending", asset),
        )


@pytest.mark.parametrize(
    "asset,shares,expected", [("stock", None, 100), ("otc_fund", 200250000, 100.25)]
)
def test_available_units_and_stale_mark(
    tmp_path: Path, asset: str, shares: int | None, expected: float
) -> None:
    quotes = Mock()
    quotes.get_realtime_quote.side_effect = OSError("unavailable")
    service = _service(tmp_path, quotes, Mock(return_value=_NOW))
    _seed(service, asset, shares)
    view = service.get_portfolio(tenant_id="t", user_id="u", refresh_quotes=True)
    position = view["positions"][0]
    assert position["latest_price"] == 10.0
    assert position["quote_stale"] is True
    assert position["available_quantity"] == expected
    assert view["summary"]["unrealized_pnl"] == 0
    quotes.get_realtime_quote.assert_called_once_with(
        "s", asset_type=asset, refresh=True
    )


def test_day_change_is_measured_against_the_previous_value(tmp_path: Path) -> None:
    quotes = Mock()
    quotes.get_realtime_quote.return_value = {
        "latest_price": "12",
        "pct_change": "20",
        "as_of": "2026-07-16",
    }
    service = _service(tmp_path, quotes, Mock(return_value=_NOW))
    _seed(service, "stock", None)
    view = service.get_portfolio(tenant_id="t", user_id="u")
    assert view["summary"]["market_value"] == 2400.0
    assert view["summary"]["day_pnl"] == 400.0
    assert view["positions"][0]["quote_stale"] is False


def test_unchanged_value_samples_at_a_full_minute(tmp_path: Path) -> None:
    clock = Mock(return_value=_NOW)
    service = _service(tmp_path, Mock(), clock)
    for tick, n in [(0, 1), (59, 1), (60, 2)]:
        clock.return_value = _NOW + timedelta(seconds=tick)
        view = service.get_portfolio(tenant_id="t", user_id="u", refresh_quotes=True)
        assert len(view["equity_curve"]) == n
