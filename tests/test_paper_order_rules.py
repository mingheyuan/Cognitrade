"""Exchange fees, NAV profile normalization and stored order compatibility."""

import sqlite3
from contextlib import closing
from decimal import Decimal

import pytest

from research_system.api.paper_trading_service import (
    PaperTradingError,
    PaperTradingService,
)


@pytest.mark.parametrize("side,duty", [("buy", "0"), ("sell", "0.01")])
def test_sell_duty_rounds_half_up_independently_of_minimum_commission(
    side: str, duty: str
) -> None:
    profile = PaperTradingService._execution_profile(None)
    fees = PaperTradingService._fees(Decimal(10), side=side, execution_profile=profile)
    assert fees == (Decimal(5), Decimal("0.00"), Decimal(duty))


@pytest.mark.parametrize("asset", ["exchange_fund", "otc_fund"])
def test_stock_taxes_are_rejected_on_fund_profiles(asset: str) -> None:
    with pytest.raises(PaperTradingError) as exc:
        PaperTradingService._execution_profile(
            {"asset_type": asset, "stamp_duty_rate": "0.0005"}
        )
    assert exc.value.code == "invalid_execution_profile"


def test_nav_profile_read_write_keeps_confirmation_periods() -> None:
    profile = PaperTradingService._execution_profile(
        {
            "asset_type": "otc_fund",
            "settlement": "T+1",
            "subscription_confirmation_days": 2,
            "redemption_confirmation_days": 4,
        }
    )
    assert profile["settlement"] == "NAV"
    with closing(sqlite3.connect(":memory:")) as conn:
        conn.row_factory = sqlite3.Row
        row = conn.execute(
            "SELECT ? AS execution_profile_json",
            (PaperTradingService._execution_profile_json(profile),),
        ).fetchone()
        restored = PaperTradingService._stored_execution_profile(row)
    assert restored == profile
    assert restored["subscription_confirmation_days"] == 2
    assert restored["redemption_confirmation_days"] == 4


def test_replay_compares_limit_in_micros() -> None:
    with closing(sqlite3.connect(":memory:")) as connection:
        connection.row_factory = sqlite3.Row
        stored = connection.execute(
            "SELECT 'buy' AS side,100 AS quantity,'limit' AS order_type,10000000 AS limit_price_micros"
        ).fetchone()
    profile = PaperTradingService._execution_profile(None)
    PaperTradingService._assert_idempotent_order(
        stored,
        side="buy",
        quantity=100,
        order_type="limit",
        limit_price=Decimal("10.0000004"),
        execution_profile=profile,
    )
    with pytest.raises(PaperTradingError) as exc:
        PaperTradingService._assert_idempotent_order(
            stored,
            side="buy",
            quantity=100,
            order_type="limit",
            limit_price=Decimal("10.0000005"),
            execution_profile=profile,
        )
    assert exc.value.code == "idempotency_key_reused"
    assert exc.value.status_code == 409


def test_legacy_profile_without_a_column_keeps_default_stock_rules() -> None:
    with closing(sqlite3.connect(":memory:")) as conn:
        conn.row_factory = sqlite3.Row
        previous = conn.execute("SELECT 1 AS quantity").fetchone()
    assert PaperTradingService._stored_execution_profile(
        previous
    ) == PaperTradingService._execution_profile(None)
