"""Read positions and mark simulated holdings after releasing the account lock."""

from __future__ import annotations

import sqlite3
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime
from decimal import ROUND_HALF_UP, Decimal
from typing import NamedTuple, Protocol

from research_system.api.finance_market_data_service import FinanceMarketDataError
from research_system.api.paper_accounts import PaperAccountStore, PaperTradingError
from research_system.common import parse_bounded_float
from research_system.runtime import generate_ulid, record_runtime_failure


class _PortfolioBook(NamedTuple):
    account: sqlite3.Row
    lots: list[sqlite3.Row]
    reserved_sells: dict[str, int]
    reserved_shares: dict[str, int]
    frozen_cash_cents: int
    open_order_count: int
    pending_otc_count: int
    realized_pnl_cents: int


@dataclass
class _Position:
    symbol: str
    name: str
    asset_type: str
    shares_micros: int = 0
    available_shares_micros: int = 0
    cost_basis_micros: int = 0


class _Mark(NamedTuple):
    price: Decimal
    pct_change: float | None
    market_value_cents: int
    cost_basis_cents: int
    day_pnl_cents: int
    as_of: object
    stale: bool


class _RealtimeQuote(Protocol):
    def __call__(
        self, symbol: str, *, asset_type: str, refresh: bool,
    ) -> Mapping[str, object]: ...


class _Valuation(NamedTuple):
    positions: list[dict[str, object]]
    market_value_cents: int
    cost_basis_cents: int
    day_pnl_cents: int


def _group_positions(lots: list[sqlite3.Row], today: str) -> list[_Position]:
    positions: dict[str, _Position] = {}
    for lot in lots:
        symbol = str(lot["symbol"])
        lot_keys = set(lot.keys())
        asset_type = str(lot["asset_type"] or "stock") if "asset_type" in lot_keys else "stock"
        shares = (
            int(lot["remaining_shares_micros"])
            if "remaining_shares_micros" in lot_keys and lot["remaining_shares_micros"] is not None
            else int(lot["remaining_quantity"]) * 1_000_000
        )
        if shares <= 0:
            continue
        position = positions.setdefault(symbol, _Position(symbol, str(lot["security_name"]), asset_type))
        position.shares_micros += shares
        if str(lot["available_date"]) <= today:
            position.available_shares_micros += shares
        # Truncate each lot's fractional micros before accumulating the position.
        position.cost_basis_micros += (int(lot["unit_cost_micros"]) * shares) // 1_000_000
    return list(positions.values())


class PaperPortfolio(PaperAccountStore):
    def _portfolio_book(self, tenant_id: str, user_id: str) -> _PortfolioBook:
        with self._lock, self._connection() as connection:
            account = self._active_account(connection, tenant_id=tenant_id, user_id=user_id)
            lots = connection.execute(
                """
                SELECT * FROM paper_position_lots
                WHERE account_id = ?
                  AND (remaining_quantity > 0 OR COALESCE(remaining_shares_micros, 0) > 0)
                ORDER BY symbol, acquired_at, lot_id
                """,
                (account["account_id"],),
            ).fetchall()
            reserved_sell_rows = connection.execute(
                """
                SELECT symbol,
                       COALESCE(SUM(reserved_quantity), 0) AS reserved_quantity,
                       COALESCE(SUM(reserved_shares_micros), 0) AS reserved_shares_micros
                FROM paper_orders
                WHERE account_id = ? AND status IN ('pending', 'pending_nav') AND side = 'sell'
                GROUP BY symbol
                """,
                (account["account_id"],),
            ).fetchall()
            reserved_sells = {
                str(row["symbol"]): int(row["reserved_quantity"])
                for row in reserved_sell_rows
            }
            reserved_sell_shares = {
                str(row["symbol"]): int(row["reserved_shares_micros"])
                for row in reserved_sell_rows
            }
            frozen_cash_cents = self._frozen_cash_cents(
                connection,
                account_id=str(account["account_id"]),
            )
            open_order_count = int(
                connection.execute(
                    "SELECT COUNT(*) AS count FROM paper_orders WHERE account_id = ? AND status IN ('pending', 'pending_nav')",
                    (account["account_id"],),
                ).fetchone()["count"]
            )
            pending_otc_count = int(
                connection.execute(
                    "SELECT COUNT(*) AS count FROM paper_orders WHERE account_id = ? AND status = 'pending_nav'",
                    (account["account_id"],),
                ).fetchone()["count"]
            )
            realized_row = connection.execute(
                """
                SELECT COALESCE(SUM(realized_pnl_cents), 0) AS realized_cents
                FROM paper_orders
                WHERE account_id = ? AND status = 'filled' AND realized_pnl_cents IS NOT NULL
                """,
                (account["account_id"],),
            ).fetchone()
            realized_pnl_cents = int(realized_row["realized_cents"])

        return _PortfolioBook(
            account, lots, reserved_sells, reserved_sell_shares, frozen_cash_cents,
            open_order_count, pending_otc_count, realized_pnl_cents,
        )

    def _value_positions(
        self, book: _PortfolioBook, today: str, quote_for: _RealtimeQuote, refresh: bool,
    ) -> _Valuation:
        positions: list[dict[str, object]] = []
        market_value = cost = day_pnl = 0
        for position in _group_positions(book.lots, today):
            mark = self._mark_position(position, quote_for, refresh)
            market_value += mark.market_value_cents
            cost += mark.cost_basis_cents
            day_pnl += mark.day_pnl_cents
            positions.append(self._position_payload(position, mark, book))
        return _Valuation(positions, market_value, cost, day_pnl)

    def _mark_position(
        self, position: _Position, quote_for: _RealtimeQuote, refresh: bool,
    ) -> _Mark:
        shares = Decimal(position.shares_micros) / Decimal(1_000_000)
        try:
            quote = quote_for(position.symbol, asset_type=position.asset_type, refresh=refresh)
            price = self._decimal(quote["latest_price"])
            stale = False
        except (FinanceMarketDataError, PaperTradingError, OSError, KeyError) as exc:
            # Keep the valuation at cost and distinguish it from a current quote.
            record_runtime_failure("paper.mark", exc)
            price = Decimal(position.cost_basis_micros) / Decimal(position.shares_micros)
            quote = {"as_of": None, "source": {}}
            stale = True
        market_value = self._to_cents(price * shares)
        cost_basis = self._to_cents(Decimal(position.cost_basis_micros) / Decimal(1_000_000))
        change = parse_bounded_float(quote.get("pct_change"))
        day_pnl = 0
        if change is not None and (100.0 + change) > 0:
            previous = Decimal(market_value) / (Decimal(1) + Decimal(str(change)) / Decimal(100))
            day_pnl = int((Decimal(market_value) - previous).to_integral_value(rounding=ROUND_HALF_UP))
        return _Mark(price, change, market_value, cost_basis, day_pnl, quote.get("as_of"), stale)

    def _position_payload(
        self, position: _Position, mark: _Mark, book: _PortfolioBook,
    ) -> dict[str, object]:
        shares = position.shares_micros
        avg_cost = (position.cost_basis_micros * 1_000_000) // shares
        if position.asset_type == "otc_fund":
            free = max(position.available_shares_micros - book.reserved_shares.get(position.symbol, 0), 0)
            quantity = self._from_micros(shares)
            available = self._from_micros(free)
        else:
            quantity = shares // 1_000_000
            whole = position.available_shares_micros // 1_000_000
            available = max(whole - book.reserved_sells.get(position.symbol, 0), 0)
        pnl = mark.market_value_cents - mark.cost_basis_cents
        return {
            "symbol": position.symbol,
            "name": position.name,
            "asset_type": position.asset_type,
            "quantity": quantity,
            "shares": self._from_micros(shares),
            "available_quantity": available,
            "average_cost": self._from_micros(avg_cost),
            "latest_price": float(mark.price),
            "pct_change": mark.pct_change,
            "market_value": self._from_cents(mark.market_value_cents),
            "cost_basis": self._from_cents(mark.cost_basis_cents),
            "unrealized_pnl": self._from_cents(pnl),
            "unrealized_pnl_pct": self._percentage(pnl, mark.cost_basis_cents),
            "day_pnl": self._from_cents(mark.day_pnl_cents),
            "quote_as_of": mark.as_of,
            "quote_stale": mark.stale,
        }

    def _record_and_list_equity_curve(
        self,
        *,
        account_id: str,
        as_of: str,
        equity_cents: int,
        cash_cents: int,
        market_value_cents: int,
        total_pnl_cents: int,
        total_return_pct: float,
        record: bool,
    ) -> list[dict[str, object]]:
        with self._lock, self._connection() as connection:
            latest = connection.execute(
                """
                SELECT * FROM paper_equity_snapshots
                WHERE account_id = ?
                ORDER BY created_at DESC LIMIT 1
                """,
                (account_id,),
            ).fetchone()
            should_insert = latest is None
            if latest is not None and record:
                try:
                    prev_dt = datetime.fromisoformat(str(latest["created_at"]))
                    cur_dt = datetime.fromisoformat(as_of)
                    elapsed = abs((cur_dt - prev_dt).total_seconds())
                except (TypeError, ValueError) as exc:
                    # A malformed historical timestamp cannot suppress the next equity sample.
                    record_runtime_failure("paper.equity_time", exc)
                    should_insert = True
                else:
                    should_insert = int(latest["equity_cents"]) != equity_cents or elapsed >= 60.0
            if should_insert:
                connection.execute(
                    """
                    INSERT INTO paper_equity_snapshots (
                        snapshot_id, account_id, as_of, equity_cents, cash_cents,
                        market_value_cents, total_pnl_cents, total_return_pct, created_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        generate_ulid(),
                        account_id,
                        as_of,
                        equity_cents,
                        cash_cents,
                        market_value_cents,
                        total_pnl_cents,
                        total_return_pct,
                        as_of,
                    ),
                )
            rows = connection.execute(
                """
                SELECT as_of, equity_cents, cash_cents, market_value_cents, total_pnl_cents, total_return_pct
                FROM paper_equity_snapshots
                WHERE account_id = ?
                ORDER BY created_at DESC LIMIT 60
                """,
                (account_id,),
            ).fetchall()
        return [
            {
                "as_of": str(row["as_of"]),
                "equity": self._from_cents(int(row["equity_cents"])),
                "cash": self._from_cents(int(row["cash_cents"])),
                "market_value": self._from_cents(int(row["market_value_cents"])),
                "total_pnl": self._from_cents(int(row["total_pnl_cents"])),
                "total_return_pct": float(row["total_return_pct"]),
            }
            for row in reversed(rows)
        ]
