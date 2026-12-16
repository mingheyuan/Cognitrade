"""Account upgrades and atomic capital resets for the local simulation."""

import sqlite3
from contextlib import closing
from datetime import UTC, datetime
from pathlib import Path
from unittest.mock import Mock, patch

import pytest

from research_system.api.paper_trading_service import (
    PaperTradingError,
    PaperTradingService,
)


def _service(path: Path) -> PaperTradingService:
    matcher = Mock()
    matcher.status.return_value = {"engine": "test"}
    calendar = Mock()
    calendar.rule_summary.return_value = {}
    return PaperTradingService(
        database_path=path,
        market_data=Mock(),
        trading_calendar=calendar,
        matcher=matcher,
        clock=lambda: datetime(2026, 7, 16, tzinfo=UTC),
    )


def test_partial_column_upgrade_and_reopen_keep_existing_values(tmp_path: Path) -> None:
    db = tmp_path / "old.db"
    with closing(sqlite3.connect(db)) as connection, connection:
        connection.executescript("""
        CREATE TABLE paper_orders (order_id TEXT PRIMARY KEY, account_id TEXT NOT NULL,
            created_at TEXT NOT NULL, order_type TEXT NOT NULL DEFAULT 'market');
        INSERT INTO paper_orders VALUES('o','a','2026-01-05','limit');
        CREATE TABLE paper_position_lots(lot_id TEXT PRIMARY KEY, account_id TEXT NOT NULL,
            symbol TEXT NOT NULL,available_date TEXT NOT NULL);
        INSERT INTO paper_position_lots VALUES ('l','a','s','2026-01-06');
        """)
    for _ in range(2):
        with _service(db)._connection() as connection:
            order = connection.execute(
                "SELECT order_type,asset_type,execution_profile_json,reserved_cash_cents FROM paper_orders"
            ).fetchone()
            assert tuple(order) == ("limit", "stock", "{}", 0)
            lot = connection.execute(
                "SELECT available_date,remaining_shares_micros FROM paper_position_lots"
            ).fetchone()
            assert tuple(lot) == ("2026-01-06", None)
            assert connection.execute("PRAGMA user_version").fetchone()[0] == 4
            assert connection.execute("PRAGMA foreign_keys").fetchone()[0] == 1


def test_interrupted_reset_keeps_the_previous_active_account(tmp_path: Path) -> None:
    service = _service(tmp_path / "reset.db")
    current = service.get_account(tenant_id="t", user_id="u")
    with (
        patch.object(
            service,
            "_insert_account",
            side_effect=sqlite3.OperationalError("interrupted"),
        ),
        pytest.raises(sqlite3.OperationalError),
    ):
        service.reset_account(tenant_id="t", user_id="u", initial_cash=30000)
    assert service.get_account(tenant_id="t", user_id="u") == current


def test_reset_rounds_half_up_and_is_scoped_by_tenant(tmp_path: Path) -> None:
    service = _service(tmp_path / "round.db")
    first = service.get_account(tenant_id="a", user_id="u")
    other = service.get_account(tenant_id="b", user_id="u")
    second = service.reset_account(tenant_id="a", user_id="u", initial_cash="10000.005")
    assert second["generation"] == first["generation"] + 1
    assert second["cash"] == 10000.01
    assert service.get_account(tenant_id="b", user_id="u") == other


@pytest.mark.parametrize(
    "value,code",
    [
        ("9999.999", "invalid_initial_cash"),
        ("1000000000.01", "invalid_initial_cash"),
        ("NaN", "invalid_number"),
    ],
)
def test_invalid_capital_cannot_replace_a_generation(
    tmp_path: Path, value: str, code: str
) -> None:
    service = _service(tmp_path / "limits.db")
    account = service.get_account(tenant_id="t", user_id="u")
    with pytest.raises(PaperTradingError) as error:
        service.reset_account(tenant_id="t", user_id="u", initial_cash=value)
    assert error.value.code == code
    assert service.get_account(tenant_id="t", user_id="u") == account
