"""Persistence, balances and fixed precision amounts for simulated accounts."""

from __future__ import annotations

import sqlite3
from collections.abc import Callable, Iterator
from contextlib import closing, contextmanager
from datetime import datetime
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation
from pathlib import Path
from threading import RLock
from typing import Any

from research_system.common import timestamp_iso
from research_system.runtime import generate_ulid

CENT = Decimal("0.01")
MICRO = Decimal("0.000001")
DEFAULT_INITIAL_CASH = Decimal(1_000_000)

_LEDGER_DDL = """
                PRAGMA journal_mode = WAL;
                PRAGMA foreign_keys = ON;
                CREATE TABLE IF NOT EXISTS paper_accounts (
                    account_id TEXT PRIMARY KEY,
                    tenant_id TEXT NOT NULL,
                    user_id TEXT NOT NULL,
                    generation INTEGER NOT NULL,
                    status TEXT NOT NULL CHECK (status IN ('active', 'archived')),
                    initial_cash_cents INTEGER NOT NULL,
                    cash_cents INTEGER NOT NULL,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL,
                    UNIQUE (tenant_id, user_id, generation)
                );
                CREATE UNIQUE INDEX IF NOT EXISTS one_active_paper_account
                    ON paper_accounts (tenant_id, user_id) WHERE status = 'active';
                CREATE TABLE IF NOT EXISTS paper_orders (
                    order_id TEXT PRIMARY KEY,
                    account_id TEXT NOT NULL REFERENCES paper_accounts(account_id),
                    client_order_id TEXT NOT NULL,
                    symbol TEXT NOT NULL,
                    security_name TEXT NOT NULL,
                    side TEXT NOT NULL CHECK (side IN ('buy', 'sell')),
                    quantity INTEGER NOT NULL,
                    quote_price_micros INTEGER NOT NULL,
                    fill_price_micros INTEGER NOT NULL,
                    gross_amount_cents INTEGER NOT NULL,
                    commission_cents INTEGER NOT NULL,
                    transfer_fee_cents INTEGER NOT NULL,
                    stamp_duty_cents INTEGER NOT NULL,
                    total_fees_cents INTEGER NOT NULL,
                    cash_effect_cents INTEGER NOT NULL,
                    realized_pnl_cents INTEGER,
                    quote_as_of TEXT,
                    quote_source TEXT,
                    trade_date TEXT,
                    status TEXT NOT NULL,
                    created_at TEXT NOT NULL,
                    order_type TEXT NOT NULL DEFAULT 'market',
                    limit_price_micros INTEGER,
                    matching_engine TEXT NOT NULL DEFAULT 'cognitrade-compatible',
                    reserved_cash_cents INTEGER NOT NULL DEFAULT 0,
                    reserved_quantity INTEGER NOT NULL DEFAULT 0,
                    updated_at TEXT,
                    filled_at TEXT,
                    execution_profile_json TEXT NOT NULL DEFAULT '{}',
                    UNIQUE (account_id, client_order_id)
                );
                CREATE INDEX IF NOT EXISTS paper_orders_account_created
                    ON paper_orders (account_id, created_at DESC);
                CREATE TABLE IF NOT EXISTS paper_position_lots (
                    lot_id TEXT PRIMARY KEY,
                    account_id TEXT NOT NULL REFERENCES paper_accounts(account_id),
                    source_order_id TEXT NOT NULL REFERENCES paper_orders(order_id),
                    symbol TEXT NOT NULL,
                    security_name TEXT NOT NULL,
                    original_quantity INTEGER NOT NULL,
                    remaining_quantity INTEGER NOT NULL,
                    unit_cost_micros INTEGER NOT NULL,
                    acquired_at TEXT NOT NULL,
                    available_date TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS paper_lots_account_symbol
                    ON paper_position_lots (account_id, symbol, available_date);
                PRAGMA user_version = 4;
                """

# Keep upgrades in their original order, including on partially upgraded databases.
_ADDED_COLUMNS = (
    ("paper_orders", "trade_date", "TEXT"),
    ("paper_orders", "order_type", "TEXT NOT NULL DEFAULT 'market'"),
    ("paper_orders", "limit_price_micros", "INTEGER"),
    (
        "paper_orders",
        "matching_engine",
        "TEXT NOT NULL DEFAULT 'cognitrade-compatible'",
    ),
    ("paper_orders", "reserved_cash_cents", "INTEGER NOT NULL DEFAULT 0"),
    ("paper_orders", "reserved_quantity", "INTEGER NOT NULL DEFAULT 0"),
    ("paper_orders", "updated_at", "TEXT"),
    ("paper_orders", "filled_at", "TEXT"),
    ("paper_orders", "execution_profile_json", "TEXT NOT NULL DEFAULT '{}'"),
    ("paper_orders", "asset_type", "TEXT NOT NULL DEFAULT 'stock'"),
    ("paper_orders", "amount_cents", "INTEGER"),
    ("paper_orders", "shares_micros", "INTEGER"),
    ("paper_orders", "reserved_shares_micros", "INTEGER NOT NULL DEFAULT 0"),
    ("paper_orders", "confirm_date", "TEXT"),
    ("paper_position_lots", "asset_type", "TEXT NOT NULL DEFAULT 'stock'"),
    ("paper_position_lots", "original_shares_micros", "INTEGER"),
    ("paper_position_lots", "remaining_shares_micros", "INTEGER"),
)


class PaperTradingError(ValueError):
    def __init__(
        self,
        code: str,
        message: str,
        *,
        status_code: int = 422,
        details: dict[str, Any] | None = None,
    ) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.status_code = status_code
        self.details = details


class PaperAccountStore:
    database_path: Path
    clock: Callable[[], datetime]
    _lock: RLock

    def _initialize_schema(self) -> None:
        with self._lock, self._connection() as connection:
            connection.executescript(_LEDGER_DDL)
            for table, column, declaration in _ADDED_COLUMNS:
                self._ensure_column(connection, table, column, declaration)
            connection.execute(
                """
                CREATE TABLE IF NOT EXISTS paper_equity_snapshots (
                    snapshot_id TEXT PRIMARY KEY,
                    account_id TEXT NOT NULL REFERENCES paper_accounts(account_id),
                    as_of TEXT NOT NULL,
                    equity_cents INTEGER NOT NULL,
                    cash_cents INTEGER NOT NULL,
                    market_value_cents INTEGER NOT NULL,
                    total_pnl_cents INTEGER NOT NULL,
                    total_return_pct REAL NOT NULL,
                    created_at TEXT NOT NULL
                )
                """
            )
            connection.execute(
                """
                CREATE INDEX IF NOT EXISTS paper_equity_snapshots_account_created
                    ON paper_equity_snapshots (account_id, created_at DESC)
                """
            )

    @staticmethod
    def _ensure_column(
        connection: sqlite3.Connection, table: str, column: str, declaration: str
    ) -> None:
        columns = {
            str(row["name"])
            for row in connection.execute(f"PRAGMA table_info({table})").fetchall()
        }
        if column not in columns:
            connection.execute(f"ALTER TABLE {table} ADD COLUMN {column} {declaration}")

    def _connect(self) -> sqlite3.Connection:
        connection = sqlite3.connect(self.database_path, timeout=15)
        connection.row_factory = sqlite3.Row
        connection.execute("PRAGMA foreign_keys = ON")
        connection.execute("PRAGMA busy_timeout = 15000")
        return connection

    @contextmanager
    def _connection(self) -> Iterator[sqlite3.Connection]:
        with closing(self._connect()) as connection, connection:
            yield connection

    def _active_account(
        self, connection: sqlite3.Connection, *, tenant_id: str, user_id: str
    ) -> sqlite3.Row:
        account = self._find_active_account(
            connection, tenant_id=tenant_id, user_id=user_id
        )
        if account is not None:
            return account
        generation_row = connection.execute(
            "SELECT COALESCE(MAX(generation), 0) AS generation FROM paper_accounts WHERE tenant_id = ? AND user_id = ?",
            (tenant_id, user_id),
        ).fetchone()
        return self._insert_account(
            connection,
            tenant_id=tenant_id,
            user_id=user_id,
            generation=int(generation_row["generation"]) + 1,
            initial_cash_cents=self._to_cents(DEFAULT_INITIAL_CASH),
            now=timestamp_iso(self.clock()),
        )

    @staticmethod
    def _find_active_account(
        connection: sqlite3.Connection,
        *,
        tenant_id: str,
        user_id: str,
    ) -> sqlite3.Row | None:
        account: sqlite3.Row | None = connection.execute(
            "SELECT * FROM paper_accounts WHERE tenant_id = ? AND user_id = ? AND status = 'active'",
            (tenant_id, user_id),
        ).fetchone()
        return account

    @staticmethod
    def _insert_account(
        connection: sqlite3.Connection,
        *,
        tenant_id: str,
        user_id: str,
        generation: int,
        initial_cash_cents: int,
        now: str,
    ) -> sqlite3.Row:
        account_id = generate_ulid()
        connection.execute(
            """
            INSERT INTO paper_accounts (
                account_id, tenant_id, user_id, generation, status,
                initial_cash_cents, cash_cents, created_at, updated_at
            ) VALUES (?, ?, ?, ?, 'active', ?, ?, ?, ?)
            """,
            (
                account_id,
                tenant_id,
                user_id,
                generation,
                initial_cash_cents,
                initial_cash_cents,
                now,
                now,
            ),
        )
        account: sqlite3.Row | None = connection.execute(
            "SELECT * FROM paper_accounts WHERE account_id = ?",
            (account_id,),
        ).fetchone()
        assert account is not None
        return account

    @staticmethod
    def _consume_lots(
        connection: sqlite3.Connection,
        *,
        lots: list[sqlite3.Row],
        quantity: int,
        now: str,
    ) -> int:
        remaining_to_sell = quantity
        cost_basis_micros = 0
        for lot in lots:
            if remaining_to_sell <= 0:
                break
            consumed = min(int(lot["remaining_quantity"]), remaining_to_sell)
            next_qty = int(lot["remaining_quantity"]) - consumed
            cost_basis_micros += consumed * int(lot["unit_cost_micros"])
            connection.execute(
                """
                UPDATE paper_position_lots
                SET remaining_quantity = ?, remaining_shares_micros = ?, updated_at = ?
                WHERE lot_id = ?
                """,
                (next_qty, next_qty * 1_000_000, now, lot["lot_id"]),
            )
            remaining_to_sell -= consumed
        return cost_basis_micros

    @staticmethod
    def _frozen_cash_cents(
        connection: sqlite3.Connection,
        *,
        account_id: str,
        exclude_order_id: str | None = None,
    ) -> int:
        if exclude_order_id:
            row = connection.execute(
                """
                SELECT COALESCE(SUM(reserved_cash_cents), 0) AS frozen
                FROM paper_orders
                WHERE account_id = ? AND status IN ('pending', 'pending_nav') AND order_id != ?
                """,
                (account_id, exclude_order_id),
            ).fetchone()
        else:
            row = connection.execute(
                """
                SELECT COALESCE(SUM(reserved_cash_cents), 0) AS frozen
                FROM paper_orders
                WHERE account_id = ? AND status IN ('pending', 'pending_nav')
                """,
                (account_id,),
            ).fetchone()
        return int(row["frozen"])

    def _available_cash_cents(
        self,
        connection: sqlite3.Connection,
        *,
        account: sqlite3.Row,
        exclude_order_id: str | None = None,
    ) -> int:
        return int(account["cash_cents"]) - self._frozen_cash_cents(
            connection,
            account_id=str(account["account_id"]),
            exclude_order_id=exclude_order_id,
        )

    @staticmethod
    def _available_sell_quantity(
        connection: sqlite3.Connection,
        *,
        account_id: str,
        symbol: str,
        trade_date: str,
        exclude_order_id: str | None = None,
    ) -> int:
        lots_row = connection.execute(
            """
            SELECT COALESCE(SUM(remaining_quantity), 0) AS quantity
            FROM paper_position_lots
            WHERE account_id = ? AND symbol = ? AND remaining_quantity > 0
              AND available_date <= ?
            """,
            (account_id, symbol, trade_date),
        ).fetchone()
        if exclude_order_id:
            reserved_row = connection.execute(
                """
                SELECT COALESCE(SUM(reserved_quantity), 0) AS quantity
                FROM paper_orders
                WHERE account_id = ? AND symbol = ? AND side = 'sell'
                  AND status = 'pending' AND order_id != ?
                """,
                (account_id, symbol, exclude_order_id),
            ).fetchone()
        else:
            reserved_row = connection.execute(
                """
                SELECT COALESCE(SUM(reserved_quantity), 0) AS quantity
                FROM paper_orders
                WHERE account_id = ? AND symbol = ? AND side = 'sell'
                  AND status = 'pending'
                """,
                (account_id, symbol),
            ).fetchone()
        return max(int(lots_row["quantity"]) - int(reserved_row["quantity"]), 0)

    @staticmethod
    def _decimal(value: object) -> Decimal:
        try:
            result = Decimal(str(value))
        except (InvalidOperation, ValueError) as exc:
            raise PaperTradingError("invalid_number", "金额或价格格式无效") from exc
        if not result.is_finite():
            raise PaperTradingError("invalid_number", "金额或价格必须是有限数值")
        return result

    @staticmethod
    def _to_cents(value: Decimal) -> int:
        return int(
            (value.quantize(CENT, rounding=ROUND_HALF_UP) * 100).to_integral_value()
        )

    @staticmethod
    def _from_cents(value: int) -> float:
        return float((Decimal(value) / 100).quantize(CENT))

    @staticmethod
    def _to_micros(value: Decimal) -> int:
        return int(
            (
                value.quantize(MICRO, rounding=ROUND_HALF_UP) * 1_000_000
            ).to_integral_value()
        )

    @staticmethod
    def _from_micros(value: int) -> float:
        return float((Decimal(value) / 1_000_000).quantize(MICRO))

    @staticmethod
    def _percentage(numerator_cents: int, denominator_cents: int) -> float | None:
        if denominator_cents == 0:
            return None
        return float(
            (Decimal(numerator_cents) / Decimal(denominator_cents) * 100).quantize(
                Decimal("0.0001"),
                rounding=ROUND_HALF_UP,
            )
        )

    @staticmethod
    def _consume_otc_shares(
        connection: sqlite3.Connection,
        *,
        lots: list[sqlite3.Row],
        shares_micros: int,
        now: str,
    ) -> int:
        remaining_to_redeem = shares_micros
        cost_basis_micros = 0
        for lot in lots:
            if remaining_to_redeem <= 0:
                break
            avail = int(lot["remaining_shares_micros"] or 0)
            consumed = min(avail, remaining_to_redeem)
            cost_basis_micros += (consumed * int(lot["unit_cost_micros"])) // 1_000_000
            next_micros = avail - consumed
            connection.execute(
                """
                UPDATE paper_position_lots
                SET remaining_shares_micros = ?, remaining_quantity = ?, updated_at = ?
                WHERE lot_id = ?
                """,
                (next_micros, int(next_micros // 1_000_000), now, lot["lot_id"]),
            )
            remaining_to_redeem -= consumed
        return cost_basis_micros

    @staticmethod
    def _available_otc_shares_micros(
        connection: sqlite3.Connection,
        *,
        account_id: str,
        symbol: str,
        trade_date: str,
    ) -> int:
        lots_row = connection.execute(
            """
            SELECT COALESCE(SUM(remaining_shares_micros), 0) AS shares_micros
            FROM paper_position_lots
            WHERE account_id = ? AND symbol = ? AND COALESCE(remaining_shares_micros, 0) > 0
              AND available_date <= ?
            """,
            (account_id, symbol, trade_date),
        ).fetchone()
        reserved_row = connection.execute(
            """
            SELECT COALESCE(SUM(reserved_shares_micros), 0) AS shares_micros
            FROM paper_orders
            WHERE account_id = ? AND symbol = ? AND side = 'sell'
              AND status = 'pending_nav'
            """,
            (account_id, symbol),
        ).fetchone()
        return max(
            int(lots_row["shares_micros"]) - int(reserved_row["shares_micros"]), 0
        )
