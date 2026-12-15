from __future__ import annotations

from collections.abc import Callable
from contextlib import closing, contextmanager
from datetime import UTC, date, datetime, time
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
import json
from pathlib import Path
import sqlite3
from threading import RLock
from typing import Any

from research_system.api.finance_market_data_service import FinanceMarketDataError, FinanceMarketDataService
from research_system.api.trading_calendar import AShareTradingCalendar
from research_system.api.veighna_paper_adapter import VeighNaPaperAdapter
from research_system.runtime.core.id_utils import generate_ulid
from research_system.runtime.event_store import record_runtime_failure
from research_system.runtime.presentation.display import localize_runtime_error

from research_system.common.numbers import parse_bounded_float
from research_system.common.timeutil import timestamp_iso


_CENT = Decimal("0.01")
_MICRO = Decimal("0.000001")
_COMMISSION_RATE = Decimal("0.00025")
_MIN_COMMISSION = Decimal("5")
_TRANSFER_FEE_RATE = Decimal("0.00001")
_STAMP_DUTY_RATE = Decimal("0.0005")
_DEFAULT_INITIAL_CASH = Decimal("1000000")
_DEFAULT_STOCK_EXECUTION_PROFILE = {
    "model_id": "a_stock_default_v1",
    "asset_type": "stock",
    "board_lot": 100,
    "commission_rate": float(_COMMISSION_RATE),
    "minimum_commission": float(_MIN_COMMISSION),
    "transfer_fee_rate": float(_TRANSFER_FEE_RATE),
    "stamp_duty_rate": float(_STAMP_DUTY_RATE),
    "settlement": "T+1",
}
_DEFAULT_EXCHANGE_FUND_EXECUTION_PROFILE = {
    "model_id": "exchange_fund_default_v1",
    "asset_type": "exchange_fund",
    "board_lot": 100,
    "commission_rate": float(_COMMISSION_RATE),
    "minimum_commission": float(_MIN_COMMISSION),
    "transfer_fee_rate": 0.0,
    "stamp_duty_rate": 0.0,
    "settlement": "T+1",
}
_DEFAULT_OTC_FUND_EXECUTION_PROFILE = {
    "model_id": "otc_fund_default_v1",
    "asset_type": "otc_fund",
    "board_lot": 1,
    "commission_rate": 0.0015,
    "redemption_fee_rate": 0.005,
    "minimum_commission": 0.0,
    "transfer_fee_rate": 0.0,
    "stamp_duty_rate": 0.0,
    "subscription_confirmation_days": 1,
    "redemption_confirmation_days": 2,
    "settlement": "NAV",
}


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


class PaperTradingService:
    """Persistent server-side A-share paper ledger with FIFO lots and T+1 sells."""

    def __init__(
        self,
        *,
        database_path: Path,
        market_data: FinanceMarketDataService,
        trading_calendar: AShareTradingCalendar | None = None,
        clock: Callable[[], datetime] | None = None,
        enforce_market_hours: bool = True,
        matcher: VeighNaPaperAdapter | None = None,
    ) -> None:
        self.database_path = Path(database_path)
        self.market_data = market_data
        self.trading_calendar = trading_calendar or AShareTradingCalendar()
        self.clock = clock or (lambda: datetime.now(UTC))
        self.enforce_market_hours = bool(enforce_market_hours)
        self.database_path.parent.mkdir(parents=True, exist_ok=True)
        self.matcher = matcher or VeighNaPaperAdapter(
            runtime_root=self.database_path.parent / "veighna_runtime"
        )
        self._lock = RLock()
        self._initialize_schema()

    def get_account(self, *, tenant_id: str, user_id: str) -> dict[str, Any]:
        with self._lock, self._connection() as connection:
            account = self._active_account(connection, tenant_id=tenant_id, user_id=user_id)
            return self._account_payload(account)

    def reset_account(
        self,
        *,
        tenant_id: str,
        user_id: str,
        initial_cash: float | int | str = _DEFAULT_INITIAL_CASH,
    ) -> dict[str, Any]:
        capital = self._decimal(initial_cash)
        if capital < Decimal("10000") or capital > Decimal("1000000000"):
            raise PaperTradingError(
                "invalid_initial_cash",
                "初始资金必须在 1 万元到 10 亿元之间",
            )
        now = timestamp_iso(self.clock())
        with self._lock, self._connection() as connection:
            connection.execute("BEGIN IMMEDIATE")
            existing = self._find_active_account(connection, tenant_id=tenant_id, user_id=user_id)
            generation = 1
            if existing is not None:
                generation = int(existing["generation"]) + 1
                connection.execute(
                    "UPDATE paper_accounts SET status = 'archived', updated_at = ? WHERE account_id = ?",
                    (now, existing["account_id"]),
                )
            account = self._insert_account(
                connection,
                tenant_id=tenant_id,
                user_id=user_id,
                generation=generation,
                initial_cash_cents=self._to_cents(capital),
                now=now,
            )
            connection.commit()
            return self._account_payload(account)

    def place_order(
        self,
        *,
        tenant_id: str,
        user_id: str,
        symbol: str,
        side: str,
        quantity: int | None = None,
        client_order_id: str,
        order_type: str = "market",
        limit_price: float | int | str | None = None,
        execution_profile: dict[str, Any] | None = None,
        asset_type: str | None = None,
        amount: float | int | str | None = None,
        shares: float | int | str | None = None,
    ) -> dict[str, Any]:
        normalized_side = str(side or "").strip().lower()
        if normalized_side not in {"buy", "sell"}:
            raise PaperTradingError("invalid_order_side", "交易方向只能是 buy 或 sell")
        normalized_client_order_id = str(client_order_id or "").strip()
        if not normalized_client_order_id or len(normalized_client_order_id) > 128:
            raise PaperTradingError("invalid_client_order_id", "client_order_id 不能为空且不能超过 128 字符")

        resolved_asset_type = self._resolve_asset_type(
            symbol=symbol,
            asset_type=asset_type,
            execution_profile=execution_profile,
        )
        if resolved_asset_type == "otc_fund":
            return self._place_otc_fund_order(
                tenant_id=tenant_id,
                user_id=user_id,
                symbol=symbol,
                side=normalized_side,
                quantity=quantity,
                amount=amount,
                shares=shares,
                client_order_id=normalized_client_order_id,
                order_type=order_type,
                execution_profile=execution_profile,
            )

        if quantity is None or isinstance(quantity, bool) or int(quantity) <= 0:
            raise PaperTradingError("invalid_quantity", "委托数量必须是正整数")
        normalized_quantity = int(quantity)
        normalized_order_type = str(order_type or "").strip().lower()
        if normalized_order_type not in {"market", "limit"}:
            raise PaperTradingError("invalid_order_type", "委托类型只能是 market 或 limit")
        normalized_limit_price: Decimal | None = None
        if normalized_order_type == "limit":
            normalized_limit_price = self._decimal(limit_price)
            if normalized_limit_price <= 0:
                raise PaperTradingError("invalid_limit_price", "限价委托价格必须大于 0")
        elif limit_price not in (None, ""):
            raise PaperTradingError("unexpected_limit_price", "市价委托不能指定 limit_price")

        if execution_profile is None and resolved_asset_type == "exchange_fund":
            normalized_profile = dict(_DEFAULT_EXCHANGE_FUND_EXECUTION_PROFILE)
        else:
            normalized_profile = self._execution_profile(execution_profile)
        resolved_asset_type = str(normalized_profile["asset_type"])

        # Resolve retries before touching the quote provider. This preserves the
        # original fill even when a duplicate arrives during a provider outage.
        with self._lock, self._connection() as connection:
            account = self._active_account(connection, tenant_id=tenant_id, user_id=user_id)
            existing = connection.execute(
                "SELECT * FROM paper_orders WHERE account_id = ? AND client_order_id = ?",
                (account["account_id"], normalized_client_order_id),
            ).fetchone()
            if existing is not None:
                self._assert_idempotent_order(
                    existing,
                    side=normalized_side,
                    quantity=normalized_quantity,
                    order_type=normalized_order_type,
                    limit_price=normalized_limit_price,
                    execution_profile=normalized_profile,
                )
                payload = self._order_payload(existing)
                payload["idempotent_replay"] = True
                return payload

        trade_moment = self.clock()
        if self.enforce_market_hours and not self.trading_calendar.is_market_open(trade_moment):
            raise PaperTradingError(
                "market_closed",
                "当前不在 A 股连续竞价交易时段",
                status_code=409,
                details={
                    "timezone": "Asia/Shanghai",
                    "next_session_date": self.trading_calendar.next_session_date(trade_moment).isoformat(),
                    "sessions": ["09:30-11:30", "13:00-15:00"],
                },
            )

        # The browser never supplies an executable price. Every fill starts from
        # a fresh server-side quote so a stale/tampered client cannot mint cash.
        # Order placement is an explicit mutating action, so it may acquire a
        # live quote. Public Finance GETs use the separate DB-only get_quote.
        quote = self._acquire_quote(symbol, refresh=True, asset_type=resolved_asset_type)
        self._validate_tradable_quote(quote, side=normalized_side)
        quote_price = self._decimal(quote["latest_price"])
        match = self.matcher.match(
            symbol=str(quote["symbol"]),
            side=normalized_side,
            quantity=normalized_quantity,
            order_type=normalized_order_type,
            quote=quote,
            limit_price=normalized_limit_price,
            moment=trade_moment,
        )
        if match.fill_price is None:
            return self._place_pending_order(
                tenant_id=tenant_id,
                user_id=user_id,
                quote=quote,
                side=normalized_side,
                quantity=normalized_quantity,
                client_order_id=normalized_client_order_id,
                order_type=normalized_order_type,
                limit_price=normalized_limit_price,
                quote_price=quote_price,
                trade_moment=trade_moment,
                engine=match.engine,
                execution_profile=normalized_profile,
            )
        fill_price = match.fill_price
        gross = (fill_price * normalized_quantity).quantize(_CENT, rounding=ROUND_HALF_UP)
        commission, transfer_fee, stamp_duty = self._fees(
            gross,
            side=normalized_side,
            execution_profile=normalized_profile,
        )
        fees = commission + transfer_fee + stamp_duty
        now = timestamp_iso(trade_moment)
        trade_date = self.trading_calendar.trading_date(trade_moment)
        next_available_date = self.trading_calendar.next_trading_day(trade_date)

        with self._lock, self._connection() as connection:
            connection.execute("BEGIN IMMEDIATE")
            account = self._active_account(connection, tenant_id=tenant_id, user_id=user_id)
            existing = connection.execute(
                "SELECT * FROM paper_orders WHERE account_id = ? AND client_order_id = ?",
                (account["account_id"], normalized_client_order_id),
            ).fetchone()
            if existing is not None:
                connection.rollback()
                self._assert_idempotent_order(
                    existing,
                    side=normalized_side,
                    quantity=normalized_quantity,
                    order_type=normalized_order_type,
                    limit_price=normalized_limit_price,
                    execution_profile=normalized_profile,
                )
                payload = self._order_payload(existing)
                payload["idempotent_replay"] = True
                return payload

            board_lot = int(normalized_profile["board_lot"])
            if normalized_side == "buy" and normalized_quantity % board_lot != 0:
                connection.rollback()
                raise PaperTradingError("invalid_board_lot", f"买入数量必须是 {board_lot} 份的整数倍")

            realized_pnl_cents: int | None = None
            total_cents = self._to_cents(gross + fees)
            if normalized_side == "buy":
                cash_cents = self._available_cash_cents(connection, account=account)
                if total_cents > cash_cents:
                    connection.rollback()
                    raise PaperTradingError(
                        "insufficient_cash",
                        "可用资金不足",
                        status_code=409,
                        details={
                            "required": self._from_cents(total_cents),
                            "available": self._from_cents(cash_cents),
                        },
                    )
                next_cash_cents = int(account["cash_cents"]) - total_cents
            else:
                lots = connection.execute(
                    """
                    SELECT * FROM paper_position_lots
                    WHERE account_id = ? AND symbol = ? AND remaining_quantity > 0 AND available_date <= ?
                    ORDER BY acquired_at ASC, lot_id ASC
                    """,
                    (account["account_id"], str(quote["symbol"]), trade_date.isoformat()),
                ).fetchall()
                available_quantity = self._available_sell_quantity(
                    connection,
                    account_id=str(account["account_id"]),
                    symbol=str(quote["symbol"]),
                    trade_date=trade_date.isoformat(),
                )
                if normalized_quantity > available_quantity:
                    connection.rollback()
                    raise PaperTradingError(
                        "insufficient_position",
                        "T+1 可卖持仓不足",
                        status_code=409,
                        details={"requested": normalized_quantity, "available": available_quantity},
                    )
                if normalized_quantity % board_lot != 0 and normalized_quantity != available_quantity:
                    connection.rollback()
                    raise PaperTradingError(
                        "invalid_board_lot",
                        f"卖出数量应为 {board_lot} 份整数倍；清仓时允许卖出全部可用零份",
                    )
                cost_basis_micros = self._consume_lots(
                    connection,
                    lots=lots,
                    quantity=normalized_quantity,
                    now=now,
                )
                proceeds_cents = self._to_cents(gross - fees)
                cost_basis_cents = self._to_cents(
                    Decimal(cost_basis_micros) / Decimal("1000000")
                )
                realized_pnl_cents = proceeds_cents - cost_basis_cents
                next_cash_cents = int(account["cash_cents"]) + proceeds_cents

            order_id = generate_ulid()
            connection.execute(
                """
                INSERT INTO paper_orders (
                    order_id, account_id, client_order_id, symbol, security_name, side,
                    quantity, quote_price_micros, fill_price_micros, gross_amount_cents,
                    commission_cents, transfer_fee_cents, stamp_duty_cents,
                    total_fees_cents, cash_effect_cents, realized_pnl_cents,
                    quote_as_of, quote_source, trade_date, status, created_at
                    , order_type, limit_price_micros, matching_engine,
                    reserved_cash_cents, reserved_quantity, updated_at, filled_at
                    , execution_profile_json, asset_type, shares_micros
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'filled', ?,
                    ?, ?, ?, 0, 0, ?, ?, ?, ?, ?)
                """,
                (
                    order_id,
                    account["account_id"],
                    normalized_client_order_id,
                    str(quote["symbol"]),
                    str(quote["name"]),
                    normalized_side,
                    normalized_quantity,
                    self._to_micros(quote_price),
                    self._to_micros(fill_price),
                    self._to_cents(gross),
                    self._to_cents(commission),
                    self._to_cents(transfer_fee),
                    self._to_cents(stamp_duty),
                    self._to_cents(fees),
                    -total_cents if normalized_side == "buy" else self._to_cents(gross - fees),
                    realized_pnl_cents,
                    str(quote.get("as_of") or ""),
                    self._quote_source(quote),
                    trade_date.isoformat(),
                    now,
                    normalized_order_type,
                    self._to_micros(normalized_limit_price) if normalized_limit_price is not None else None,
                    match.engine,
                    now,
                    now,
                    self._execution_profile_json(normalized_profile),
                    resolved_asset_type,
                    normalized_quantity * 1_000_000,
                ),
            )
            if normalized_side == "buy":
                unit_cost = ((gross + fees) / normalized_quantity).quantize(_MICRO, rounding=ROUND_HALF_UP)
                connection.execute(
                    """
                    INSERT INTO paper_position_lots (
                        lot_id, account_id, source_order_id, symbol, security_name,
                        original_quantity, remaining_quantity, unit_cost_micros,
                        acquired_at, available_date, updated_at,
                        asset_type, original_shares_micros, remaining_shares_micros
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        generate_ulid(),
                        account["account_id"],
                        order_id,
                        str(quote["symbol"]),
                        str(quote["name"]),
                        normalized_quantity,
                        normalized_quantity,
                        self._to_micros(unit_cost),
                        now,
                        next_available_date.isoformat(),
                        now,
                        resolved_asset_type,
                        normalized_quantity * 1_000_000,
                        normalized_quantity * 1_000_000,
                    ),
                )
            connection.execute(
                "UPDATE paper_accounts SET cash_cents = ?, updated_at = ? WHERE account_id = ?",
                (next_cash_cents, now, account["account_id"]),
            )
            order = connection.execute(
                "SELECT * FROM paper_orders WHERE order_id = ?",
                (order_id,),
            ).fetchone()
            connection.commit()
            return self._order_payload(order)

    def get_portfolio(
        self,
        *,
        tenant_id: str,
        user_id: str,
        refresh_quotes: bool = False,
    ) -> dict[str, Any]:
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
                str(row["symbol"]): int(row["reserved_shares_micros"] or 0)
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
            realized_pnl_cents = int(realized_row["realized_cents"] or 0)

        positions_by_symbol: dict[str, dict[str, Any]] = {}
        today = self.trading_calendar.trading_date(self.clock()).isoformat()
        for lot in lots:
            symbol = str(lot["symbol"])
            lot_keys = set(lot.keys())
            asset_type = str(lot["asset_type"] or "stock") if "asset_type" in lot_keys else "stock"
            raw_shares_micros = (
                int(lot["remaining_shares_micros"])
                if ("remaining_shares_micros" in lot_keys and lot["remaining_shares_micros"] is not None)
                else int(lot["remaining_quantity"]) * 1_000_000
            )
            if raw_shares_micros <= 0:
                continue
            position = positions_by_symbol.setdefault(
                symbol,
                {
                    "symbol": symbol,
                    "name": str(lot["security_name"]),
                    "asset_type": asset_type,
                    "shares_micros": 0,
                    "available_shares_micros": 0,
                    "cost_basis_micros": 0,
                },
            )
            position["shares_micros"] += raw_shares_micros
            if str(lot["available_date"]) <= today:
                position["available_shares_micros"] += raw_shares_micros
            # Compute cost_basis in micros (price_micros * shares)
            position["cost_basis_micros"] += (
                int(lot["unit_cost_micros"]) * raw_shares_micros
            ) // 1_000_000

        positions: list[dict[str, Any]] = []
        total_market_value_cents = 0
        total_cost_basis_cents = 0
        total_day_pnl_cents = 0
        for position in positions_by_symbol.values():
            shares_micros = int(position["shares_micros"])
            shares_decimal = Decimal(shares_micros) / Decimal("1000000")
            asset_type = str(position["asset_type"])
            quote: dict[str, Any]
            try:
                quote = self._acquire_realtime_quote(
                    position["symbol"],
                    asset_type=asset_type,
                    refresh=refresh_quotes,
                )
                mark_price = self._decimal(quote["latest_price"])
                quote_stale = False
            except (FinanceMarketDataError, PaperTradingError, OSError, KeyError) as exc:
                # The existing stale flag distinguishes cost valuation from a fresh quote.
                record_runtime_failure("paper.mark", exc)
                mark_price = (
                    Decimal(position["cost_basis_micros"]) / Decimal(shares_micros)
                ) if shares_micros > 0 else Decimal("0")
                quote = {"as_of": None, "source": {}}
                quote_stale = True
            market_value_cents = self._to_cents(mark_price * shares_decimal)
            cost_basis_cents = self._to_cents(
                Decimal(position["cost_basis_micros"]) / Decimal("1000000")
            )
            pnl_cents = market_value_cents - cost_basis_cents
            pct_change = self._optional_float(quote.get("pct_change"))
            day_pnl_cents = 0
            if pct_change is not None and (100.0 + pct_change) > 0:
                prev_mv = Decimal(market_value_cents) / (Decimal("1") + Decimal(str(pct_change)) / Decimal("100"))
                day_pnl_cents = int((Decimal(market_value_cents) - prev_mv).to_integral_value(rounding=ROUND_HALF_UP))
            total_market_value_cents += market_value_cents
            total_cost_basis_cents += cost_basis_cents
            total_day_pnl_cents += day_pnl_cents

            avg_cost_micros = (
                (int(position["cost_basis_micros"]) * 1_000_000) // shares_micros
                if shares_micros > 0
                else 0
            )
            if asset_type == "otc_fund":
                avail_micros = max(
                    int(position["available_shares_micros"]) - reserved_sell_shares.get(position["symbol"], 0),
                    0,
                )
                qty_value: float | int = self._from_micros(shares_micros)
                avail_value: float | int = self._from_micros(avail_micros)
            else:
                qty_value = int(shares_micros // 1_000_000)
                avail_int = int(position["available_shares_micros"] // 1_000_000)
                avail_value = max(avail_int - reserved_sells.get(position["symbol"], 0), 0)

            positions.append(
                {
                    "symbol": position["symbol"],
                    "name": position["name"],
                    "asset_type": asset_type,
                    "quantity": qty_value,
                    "shares": self._from_micros(shares_micros),
                    "available_quantity": avail_value,
                    "average_cost": self._from_micros(avg_cost_micros),
                    "latest_price": float(mark_price),
                    "pct_change": pct_change,
                    "market_value": self._from_cents(market_value_cents),
                    "cost_basis": self._from_cents(cost_basis_cents),
                    "unrealized_pnl": self._from_cents(pnl_cents),
                    "unrealized_pnl_pct": self._percentage(pnl_cents, cost_basis_cents),
                    "day_pnl": self._from_cents(day_pnl_cents),
                    "quote_as_of": quote.get("as_of"),
                    "quote_stale": quote_stale,
                }
            )

        cash_cents = int(account["cash_cents"])
        # Note: cash_cents stays untouched on pending buys (only reserved_cash_cents tracks pending buys),
        # so equity is cash_cents + total_market_value_cents; subtract realized+unrealized nicely reconciles with initial_cash.
        equity_cents = cash_cents + total_market_value_cents
        initial_cash_cents = int(account["initial_cash_cents"])
        unrealized_pnl_cents = total_market_value_cents - total_cost_basis_cents
        total_pnl_cents = equity_cents - initial_cash_cents
        total_return_pct = self._percentage(total_pnl_cents, initial_cash_cents)
        now_iso = timestamp_iso(self.clock())

        equity_curve = self._record_and_list_equity_curve(
            account_id=str(account["account_id"]),
            as_of=now_iso,
            equity_cents=equity_cents,
            cash_cents=cash_cents,
            market_value_cents=total_market_value_cents,
            total_pnl_cents=total_pnl_cents,
            total_return_pct=float(total_return_pct or 0.0),
            record=refresh_quotes or bool(positions),
        )

        return {
            "account": self._account_payload(account),
            "summary": {
                "cash": self._from_cents(cash_cents - frozen_cash_cents),
                "cash_balance": self._from_cents(cash_cents),
                "frozen_cash": self._from_cents(frozen_cash_cents),
                "market_value": self._from_cents(total_market_value_cents),
                "equity": self._from_cents(equity_cents),
                "cost_basis": self._from_cents(total_cost_basis_cents),
                "unrealized_pnl": self._from_cents(unrealized_pnl_cents),
                "realized_pnl": self._from_cents(realized_pnl_cents),
                "day_pnl": self._from_cents(total_day_pnl_cents),
                "total_pnl": self._from_cents(total_pnl_cents),
                "total_return_pct": total_return_pct,
                "position_count": len(positions),
                "open_order_count": open_order_count,
                "pending_otc_count": pending_otc_count,
            },
            "positions": positions,
            "equity_curve": equity_curve,
            "as_of": now_iso,
        }

    def list_orders(
        self,
        *,
        tenant_id: str,
        user_id: str,
        limit: int = 50,
        offset: int = 0,
    ) -> list[dict[str, Any]]:
        normalized_limit = min(max(int(limit), 1), 200)
        normalized_offset = max(int(offset), 0)
        with self._lock, self._connection() as connection:
            account = self._active_account(connection, tenant_id=tenant_id, user_id=user_id)
            rows = connection.execute(
                "SELECT * FROM paper_orders WHERE account_id = ? ORDER BY created_at DESC LIMIT ? OFFSET ?",
                (account["account_id"], normalized_limit, normalized_offset),
            ).fetchall()
            return [self._order_payload(row) for row in rows]

    def count_orders(self, *, tenant_id: str, user_id: str) -> int:
        with self._lock, self._connection() as connection:
            account = self._active_account(connection, tenant_id=tenant_id, user_id=user_id)
            row = connection.execute(
                "SELECT COUNT(*) AS count FROM paper_orders WHERE account_id = ?",
                (account["account_id"],),
            ).fetchone()
            return int(row["count"])

    def engine_status(self) -> dict[str, Any]:
        status_payload = dict(self.matcher.status())
        caps = dict(status_payload.get("capabilities") or {})
        caps.update(
            {
                "exchange_fund": True,
                "otc_fund": True,
                "realtime_pnl": True,
                "fund_accounting": True,
            }
        )
        status_payload["capabilities"] = caps
        return status_payload

    def cancel_order(
        self,
        *,
        tenant_id: str,
        user_id: str,
        order_id: str,
    ) -> dict[str, Any]:
        now = timestamp_iso(self.clock())
        with self._lock, self._connection() as connection:
            connection.execute("BEGIN IMMEDIATE")
            account = self._active_account(connection, tenant_id=tenant_id, user_id=user_id)
            order = connection.execute(
                "SELECT * FROM paper_orders WHERE account_id = ? AND order_id = ?",
                (account["account_id"], str(order_id)),
            ).fetchone()
            if order is None:
                raise PaperTradingError("order_not_found", "未找到指定模拟委托", status_code=404)
            if str(order["status"]) not in {"pending", "pending_nav"}:
                raise PaperTradingError(
                    "order_not_cancellable",
                    "只有待成交或待确认净值委托可以撤销",
                    status_code=409,
                )
            connection.execute(
                """
                UPDATE paper_orders
                SET status = 'cancelled', reserved_cash_cents = 0,
                    reserved_quantity = 0, reserved_shares_micros = 0, updated_at = ?
                WHERE order_id = ?
                """,
                (now, order_id),
            )
            updated = connection.execute(
                "SELECT * FROM paper_orders WHERE order_id = ?",
                (order_id,),
            ).fetchone()
            connection.commit()
            return self._order_payload(updated)

    def match_open_orders(
        self,
        *,
        tenant_id: str,
        user_id: str,
        refresh: bool = True,
        force_confirm_otc: bool = False,
    ) -> dict[str, Any]:
        trade_moment = self.clock()
        otc_result = self.settle_pending_otc_orders(
            tenant_id=tenant_id,
            user_id=user_id,
            refresh=refresh,
            force_confirm=force_confirm_otc,
        )
        with self._lock, self._connection() as connection:
            account = self._active_account(connection, tenant_id=tenant_id, user_id=user_id)
            pending = connection.execute(
                """
                SELECT * FROM paper_orders
                WHERE account_id = ? AND status = 'pending'
                ORDER BY created_at, order_id
                """,
                (account["account_id"],),
            ).fetchall()

        if (
            self.enforce_market_hours
            and not self.trading_calendar.is_market_open(trade_moment)
        ):
            if otc_result["settled_count"] > 0 or (force_confirm_otc and not pending):
                return {
                    "matched": otc_result["settled"],
                    "unchanged_order_ids": otc_result["pending_order_ids"],
                    "errors": otc_result["errors"],
                    "matched_count": otc_result["settled_count"],
                    "otc_settled_count": otc_result["settled_count"],
                    "pending_count": len(pending) + len(otc_result["pending_order_ids"]),
                }
            raise PaperTradingError(
                "market_closed",
                "当前不在 A 股连续竞价交易时段，挂单保持待成交",
                status_code=409,
            )

        matched: list[dict[str, Any]] = list(otc_result["settled"])
        unchanged: list[str] = list(otc_result["pending_order_ids"])
        errors: list[dict[str, str]] = list(otc_result["errors"])
        quote_cache: dict[tuple[str, str], dict[str, Any]] = {}
        for order in pending:
            symbol = str(order["symbol"])
            order_keys = set(order.keys())
            asset_type = str(order["asset_type"] or "stock") if "asset_type" in order_keys else "stock"
            try:
                quote = quote_cache.get((asset_type, symbol))
                if quote is None:
                    quote = self._acquire_quote(symbol, refresh=refresh, asset_type=asset_type)
                    quote_cache[(asset_type, symbol)] = quote
                self._validate_tradable_quote(quote, side=str(order["side"]))
                limit_micros = order["limit_price_micros"]
                limit_price = (
                    Decimal(int(limit_micros)) / Decimal("1000000")
                    if limit_micros is not None
                    else None
                )
                match = self.matcher.match(
                    symbol=symbol,
                    side=str(order["side"]),
                    quantity=int(order["quantity"]),
                    order_type=str(order["order_type"] or "limit"),
                    quote=quote,
                    limit_price=limit_price,
                    moment=trade_moment,
                )
                if match.fill_price is None:
                    unchanged.append(str(order["order_id"]))
                    continue
                matched.append(
                    self._fill_pending_order(
                        tenant_id=tenant_id,
                        user_id=user_id,
                        order_id=str(order["order_id"]),
                        quote=quote,
                        fill_price=match.fill_price,
                        trade_moment=trade_moment,
                        engine=match.engine,
                    )
                )
            except Exception as exc:  # noqa: BLE001 - Other open orders can still be matched independently.
                record_runtime_failure("paper.match_order", exc)
                errors.append(
                    {
                        "order_id": str(order["order_id"]),
                        "error": localize_runtime_error(exc, fallback="该委托撮合失败，请稍后重试。"),
                    }
                )
        return {
            "matched": matched,
            "unchanged_order_ids": unchanged,
            "errors": errors,
            "matched_count": len(matched),
            "otc_settled_count": otc_result["settled_count"],
            "pending_count": len(unchanged) + len(errors),
        }

    def _place_pending_order(
        self,
        *,
        tenant_id: str,
        user_id: str,
        quote: dict[str, Any],
        side: str,
        quantity: int,
        client_order_id: str,
        order_type: str,
        limit_price: Decimal | None,
        quote_price: Decimal,
        trade_moment: datetime,
        engine: str,
        execution_profile: dict[str, Any],
    ) -> dict[str, Any]:
        if order_type != "limit" or limit_price is None:
            raise PaperTradingError(
                "market_order_not_filled",
                "市价委托未能由撮合引擎成交",
                status_code=409,
            )
        board_lot = int(execution_profile["board_lot"])
        if side == "buy" and quantity % board_lot != 0:
            raise PaperTradingError("invalid_board_lot", f"买入数量必须是 {board_lot} 份的整数倍")

        now = timestamp_iso(trade_moment)
        trade_date = self.trading_calendar.trading_date(trade_moment).isoformat()
        reserved_cash_cents = 0
        reserved_quantity = 0
        with self._lock, self._connection() as connection:
            connection.execute("BEGIN IMMEDIATE")
            account = self._active_account(connection, tenant_id=tenant_id, user_id=user_id)
            existing = connection.execute(
                "SELECT * FROM paper_orders WHERE account_id = ? AND client_order_id = ?",
                (account["account_id"], client_order_id),
            ).fetchone()
            if existing is not None:
                self._assert_idempotent_order(
                    existing,
                    side=side,
                    quantity=quantity,
                    order_type=order_type,
                    limit_price=limit_price,
                    execution_profile=execution_profile,
                )
                payload = self._order_payload(existing)
                payload["idempotent_replay"] = True
                return payload

            if side == "buy":
                gross = (limit_price * quantity).quantize(_CENT, rounding=ROUND_HALF_UP)
                commission, transfer_fee, stamp_duty = self._fees(
                    gross,
                    side=side,
                    execution_profile=execution_profile,
                )
                reserved_cash_cents = self._to_cents(
                    gross + commission + transfer_fee + stamp_duty
                )
                available_cash_cents = self._available_cash_cents(connection, account=account)
                if reserved_cash_cents > available_cash_cents:
                    raise PaperTradingError(
                        "insufficient_cash",
                        "可用资金不足，无法冻结限价委托资金",
                        status_code=409,
                        details={
                            "required": self._from_cents(reserved_cash_cents),
                            "available": self._from_cents(available_cash_cents),
                        },
                    )
            else:
                available_quantity = self._available_sell_quantity(
                    connection,
                    account_id=str(account["account_id"]),
                    symbol=str(quote["symbol"]),
                    trade_date=trade_date,
                )
                if quantity > available_quantity:
                    raise PaperTradingError(
                        "insufficient_position",
                        "T+1 可卖持仓不足，无法冻结限价卖单",
                        status_code=409,
                        details={"requested": quantity, "available": available_quantity},
                    )
                if quantity % board_lot != 0 and quantity != available_quantity:
                    raise PaperTradingError(
                        "invalid_board_lot",
                        f"卖出数量应为 {board_lot} 份整数倍；清仓时允许卖出全部可用零份",
                    )
                reserved_quantity = quantity

            order_id = generate_ulid()
            connection.execute(
                """
                INSERT INTO paper_orders (
                    order_id, account_id, client_order_id, symbol, security_name, side,
                    quantity, quote_price_micros, fill_price_micros, gross_amount_cents,
                    commission_cents, transfer_fee_cents, stamp_duty_cents,
                    total_fees_cents, cash_effect_cents, realized_pnl_cents,
                    quote_as_of, quote_source, trade_date, status, created_at,
                    order_type, limit_price_micros, matching_engine,
                    reserved_cash_cents, reserved_quantity, updated_at, filled_at,
                    execution_profile_json, asset_type, shares_micros
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, 0, 0, 0, 0, 0, 0, 0, NULL,
                    ?, ?, ?, 'pending', ?, ?, ?, ?, ?, ?, ?, NULL, ?, ?, ?)
                """,
                (
                    order_id,
                    account["account_id"],
                    client_order_id,
                    str(quote["symbol"]),
                    str(quote["name"]),
                    side,
                    quantity,
                    self._to_micros(quote_price),
                    str(quote.get("as_of") or ""),
                    self._quote_source(quote),
                    trade_date,
                    now,
                    order_type,
                    self._to_micros(limit_price),
                    engine,
                    reserved_cash_cents,
                    reserved_quantity,
                    now,
                    self._execution_profile_json(execution_profile),
                    str(execution_profile["asset_type"]),
                    quantity * 1_000_000,
                ),
            )
            order = connection.execute(
                "SELECT * FROM paper_orders WHERE order_id = ?",
                (order_id,),
            ).fetchone()
            connection.commit()
            return self._order_payload(order)

    def _fill_pending_order(
        self,
        *,
        tenant_id: str,
        user_id: str,
        order_id: str,
        quote: dict[str, Any],
        fill_price: Decimal,
        trade_moment: datetime,
        engine: str,
    ) -> dict[str, Any]:
        now = timestamp_iso(trade_moment)
        trade_date = self.trading_calendar.trading_date(trade_moment)
        next_available_date = self.trading_calendar.next_trading_day(trade_date)
        with self._lock, self._connection() as connection:
            connection.execute("BEGIN IMMEDIATE")
            account = self._active_account(connection, tenant_id=tenant_id, user_id=user_id)
            order = connection.execute(
                "SELECT * FROM paper_orders WHERE account_id = ? AND order_id = ?",
                (account["account_id"], order_id),
            ).fetchone()
            if order is None:
                raise PaperTradingError("order_not_found", "未找到指定模拟委托", status_code=404)
            if str(order["status"]) != "pending":
                return self._order_payload(order)

            side = str(order["side"])
            quantity = int(order["quantity"])
            execution_profile = self._stored_execution_profile(order)
            gross = (fill_price * quantity).quantize(_CENT, rounding=ROUND_HALF_UP)
            commission, transfer_fee, stamp_duty = self._fees(
                gross,
                side=side,
                execution_profile=execution_profile,
            )
            fees = commission + transfer_fee + stamp_duty
            total_cents = self._to_cents(gross + fees)
            realized_pnl_cents: int | None = None
            if side == "buy":
                available_cash_cents = self._available_cash_cents(
                    connection,
                    account=account,
                    exclude_order_id=order_id,
                )
                if total_cents > available_cash_cents:
                    raise PaperTradingError(
                        "insufficient_cash",
                        "限价单触发时可用资金不足",
                        status_code=409,
                    )
                next_cash_cents = int(account["cash_cents"]) - total_cents
            else:
                lots = connection.execute(
                    """
                    SELECT * FROM paper_position_lots
                    WHERE account_id = ? AND symbol = ? AND remaining_quantity > 0
                      AND available_date <= ?
                    ORDER BY acquired_at ASC, lot_id ASC
                    """,
                    (account["account_id"], order["symbol"], trade_date.isoformat()),
                ).fetchall()
                available_quantity = self._available_sell_quantity(
                    connection,
                    account_id=str(account["account_id"]),
                    symbol=str(order["symbol"]),
                    trade_date=trade_date.isoformat(),
                    exclude_order_id=order_id,
                )
                if quantity > available_quantity:
                    raise PaperTradingError(
                        "insufficient_position",
                        "限价单触发时 T+1 可卖持仓不足",
                        status_code=409,
                    )
                cost_basis_micros = self._consume_lots(
                    connection,
                    lots=lots,
                    quantity=quantity,
                    now=now,
                )
                proceeds_cents = self._to_cents(gross - fees)
                realized_pnl_cents = proceeds_cents - self._to_cents(
                    Decimal(cost_basis_micros) / Decimal("1000000")
                )
                next_cash_cents = int(account["cash_cents"]) + proceeds_cents

            if side == "buy":
                unit_cost = ((gross + fees) / quantity).quantize(_MICRO, rounding=ROUND_HALF_UP)
                connection.execute(
                    """
                    INSERT INTO paper_position_lots (
                        lot_id, account_id, source_order_id, symbol, security_name,
                        original_quantity, remaining_quantity, unit_cost_micros,
                        acquired_at, available_date, updated_at,
                        asset_type, original_shares_micros, remaining_shares_micros
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        generate_ulid(),
                        account["account_id"],
                        order_id,
                        str(order["symbol"]),
                        str(order["security_name"]),
                        quantity,
                        quantity,
                        self._to_micros(unit_cost),
                        now,
                        next_available_date.isoformat(),
                        now,
                        str(execution_profile["asset_type"]),
                        quantity * 1_000_000,
                        quantity * 1_000_000,
                    ),
                )
            cash_effect_cents = (
                -total_cents if side == "buy" else self._to_cents(gross - fees)
            )
            connection.execute(
                """
                UPDATE paper_orders SET
                    quote_price_micros = ?, fill_price_micros = ?,
                    gross_amount_cents = ?, commission_cents = ?,
                    transfer_fee_cents = ?, stamp_duty_cents = ?,
                    total_fees_cents = ?, cash_effect_cents = ?,
                    realized_pnl_cents = ?, quote_as_of = ?, quote_source = ?,
                    trade_date = ?, status = 'filled', matching_engine = ?,
                    reserved_cash_cents = 0, reserved_quantity = 0,
                    updated_at = ?, filled_at = ?
                WHERE order_id = ?
                """,
                (
                    self._to_micros(self._decimal(quote["latest_price"])),
                    self._to_micros(fill_price),
                    self._to_cents(gross),
                    self._to_cents(commission),
                    self._to_cents(transfer_fee),
                    self._to_cents(stamp_duty),
                    self._to_cents(fees),
                    cash_effect_cents,
                    realized_pnl_cents,
                    str(quote.get("as_of") or ""),
                    self._quote_source(quote),
                    trade_date.isoformat(),
                    engine,
                    now,
                    now,
                    order_id,
                ),
            )
            connection.execute(
                "UPDATE paper_accounts SET cash_cents = ?, updated_at = ? WHERE account_id = ?",
                (next_cash_cents, now, account["account_id"]),
            )
            updated = connection.execute(
                "SELECT * FROM paper_orders WHERE order_id = ?",
                (order_id,),
            ).fetchone()
            connection.commit()
            return self._order_payload(updated)

    def _initialize_schema(self) -> None:
        with self._lock, self._connection() as connection:
            connection.executescript(
                """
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
            )
            self._ensure_column(connection, "paper_orders", "trade_date", "TEXT")
            self._ensure_column(connection, "paper_orders", "order_type", "TEXT NOT NULL DEFAULT 'market'")
            self._ensure_column(connection, "paper_orders", "limit_price_micros", "INTEGER")
            self._ensure_column(
                connection,
                "paper_orders",
                "matching_engine",
                "TEXT NOT NULL DEFAULT 'cognitrade-compatible'",
            )
            self._ensure_column(
                connection,
                "paper_orders",
                "reserved_cash_cents",
                "INTEGER NOT NULL DEFAULT 0",
            )
            self._ensure_column(
                connection,
                "paper_orders",
                "reserved_quantity",
                "INTEGER NOT NULL DEFAULT 0",
            )
            self._ensure_column(connection, "paper_orders", "updated_at", "TEXT")
            self._ensure_column(connection, "paper_orders", "filled_at", "TEXT")
            self._ensure_column(
                connection,
                "paper_orders",
                "execution_profile_json",
                "TEXT NOT NULL DEFAULT '{}'",
            )
            self._ensure_column(connection, "paper_orders", "asset_type", "TEXT NOT NULL DEFAULT 'stock'")
            self._ensure_column(connection, "paper_orders", "amount_cents", "INTEGER")
            self._ensure_column(connection, "paper_orders", "shares_micros", "INTEGER")
            self._ensure_column(
                connection,
                "paper_orders",
                "reserved_shares_micros",
                "INTEGER NOT NULL DEFAULT 0",
            )
            self._ensure_column(connection, "paper_orders", "confirm_date", "TEXT")
            self._ensure_column(connection, "paper_position_lots", "asset_type", "TEXT NOT NULL DEFAULT 'stock'")
            self._ensure_column(connection, "paper_position_lots", "original_shares_micros", "INTEGER")
            self._ensure_column(connection, "paper_position_lots", "remaining_shares_micros", "INTEGER")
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
    def _ensure_column(connection: sqlite3.Connection, table: str, column: str, declaration: str) -> None:
        columns = {str(row["name"]) for row in connection.execute(f"PRAGMA table_info({table})").fetchall()}
        if column not in columns:
            connection.execute(f"ALTER TABLE {table} ADD COLUMN {column} {declaration}")

    def _connect(self) -> sqlite3.Connection:
        connection = sqlite3.connect(self.database_path, timeout=15)
        connection.row_factory = sqlite3.Row
        connection.execute("PRAGMA foreign_keys = ON")
        connection.execute("PRAGMA busy_timeout = 15000")
        return connection

    @contextmanager
    def _connection(self):
        with closing(self._connect()) as connection, connection:
            yield connection

    def _active_account(self, connection: sqlite3.Connection, *, tenant_id: str, user_id: str) -> sqlite3.Row:
        account = self._find_active_account(connection, tenant_id=tenant_id, user_id=user_id)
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
            initial_cash_cents=self._to_cents(_DEFAULT_INITIAL_CASH),
            now=timestamp_iso(self.clock()),
        )

    @staticmethod
    def _find_active_account(
        connection: sqlite3.Connection,
        *,
        tenant_id: str,
        user_id: str,
    ) -> sqlite3.Row | None:
        return connection.execute(
            "SELECT * FROM paper_accounts WHERE tenant_id = ? AND user_id = ? AND status = 'active'",
            (tenant_id, user_id),
        ).fetchone()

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
        account = connection.execute(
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

    def _account_payload(self, account: sqlite3.Row) -> dict[str, Any]:
        return {
            "account_id": str(account["account_id"]),
            "generation": int(account["generation"]),
            "status": str(account["status"]),
            "currency": "CNY",
            "initial_cash": PaperTradingService._from_cents(int(account["initial_cash_cents"])),
            "cash": PaperTradingService._from_cents(int(account["cash_cents"])),
            "created_at": str(account["created_at"]),
            "updated_at": str(account["updated_at"]),
            "rules": {
                "market": "A-share paper trading",
                "default_execution_profile": dict(_DEFAULT_STOCK_EXECUTION_PROFILE),
                "short_selling": False,
                "price_source": "server-side Finance Pack quote",
                "matching_engine": self.matcher.status()["engine"],
                "market_hours_enforced": self.enforce_market_hours,
                **self.trading_calendar.rule_summary(),
            },
        }

    @staticmethod
    def _order_payload(order: sqlite3.Row) -> dict[str, Any]:
        realized = order["realized_pnl_cents"]
        keys = set(order.keys())
        limit_price_micros = order["limit_price_micros"] if "limit_price_micros" in keys else None
        asset_type = str(order["asset_type"] or "stock") if "asset_type" in keys else "stock"
        shares_micros = order["shares_micros"] if "shares_micros" in keys else None
        amount_cents = order["amount_cents"] if "amount_cents" in keys else None
        confirm_date = str(order["confirm_date"] or "") if "confirm_date" in keys else ""
        return {
            "order_id": str(order["order_id"]),
            "client_order_id": str(order["client_order_id"]),
            "symbol": str(order["symbol"]),
            "name": str(order["security_name"]),
            "asset_type": asset_type,
            "side": str(order["side"]),
            "order_type": str(order["order_type"] or "market") if "order_type" in keys else "market",
            "limit_price": (
                PaperTradingService._from_micros(int(limit_price_micros))
                if limit_price_micros is not None
                else None
            ),
            "quantity": int(order["quantity"]),
            "amount": (
                PaperTradingService._from_cents(int(amount_cents))
                if amount_cents is not None
                else None
            ),
            "shares": (
                PaperTradingService._from_micros(int(shares_micros))
                if shares_micros is not None
                else None
            ),
            "confirm_date": confirm_date,
            "quote_price": PaperTradingService._from_micros(int(order["quote_price_micros"])),
            "fill_price": PaperTradingService._from_micros(int(order["fill_price_micros"])),
            "gross_amount": PaperTradingService._from_cents(int(order["gross_amount_cents"])),
            "fees": {
                "commission": PaperTradingService._from_cents(int(order["commission_cents"])),
                "transfer_fee": PaperTradingService._from_cents(int(order["transfer_fee_cents"])),
                "stamp_duty": PaperTradingService._from_cents(int(order["stamp_duty_cents"])),
                "total": PaperTradingService._from_cents(int(order["total_fees_cents"])),
            },
            "execution_profile": PaperTradingService._stored_execution_profile(order),
            "cash_effect": PaperTradingService._from_cents(int(order["cash_effect_cents"])),
            "realized_pnl": PaperTradingService._from_cents(int(realized)) if realized is not None else None,
            "quote_as_of": str(order["quote_as_of"] or ""),
            "quote_source": str(order["quote_source"] or ""),
            "trade_date": str(order["trade_date"] or "") if "trade_date" in order.keys() else "",
            "status": str(order["status"]),
            "matching_engine": (
                str(order["matching_engine"] or "cognitrade-compatible")
                if "matching_engine" in keys
                else "cognitrade-compatible"
            ),
            "reserved_cash": (
                PaperTradingService._from_cents(int(order["reserved_cash_cents"] or 0))
                if "reserved_cash_cents" in keys
                else 0.0
            ),
            "reserved_quantity": (
                int(order["reserved_quantity"] or 0)
                if "reserved_quantity" in keys
                else 0
            ),
            "created_at": str(order["created_at"]),
            "updated_at": (
                str(order["updated_at"] or order["created_at"])
                if "updated_at" in keys
                else str(order["created_at"])
            ),
            "filled_at": (
                str(order["filled_at"] or "")
                if "filled_at" in keys
                else (str(order["created_at"]) if str(order["status"]) == "filled" else "")
            ),
            "idempotent_replay": False,
        }

    @staticmethod
    def _execution_profile(payload: dict[str, Any] | None) -> dict[str, Any]:
        supplied = dict(payload or {})
        raw_asset_type = str(supplied.get("asset_type") or _DEFAULT_STOCK_EXECUTION_PROFILE["asset_type"]).strip()
        defaults = (
            _DEFAULT_OTC_FUND_EXECUTION_PROFILE
            if raw_asset_type == "otc_fund"
            else (
                _DEFAULT_EXCHANGE_FUND_EXECUTION_PROFILE
                if raw_asset_type == "exchange_fund"
                else _DEFAULT_STOCK_EXECUTION_PROFILE
            )
        )
        allowed_keys = set(defaults) | set(_DEFAULT_STOCK_EXECUTION_PROFILE) | {
            "redemption_fee_rate",
            "subscription_confirmation_days",
            "redemption_confirmation_days",
        }
        unknown = set(supplied) - allowed_keys
        if unknown:
            raise PaperTradingError(
                "invalid_execution_profile",
                f"模拟交易执行规则包含未知字段：{', '.join(sorted(unknown))}",
            )
        values = {**defaults, **supplied}
        model_id = str(values["model_id"] or "").strip()
        if not model_id or len(model_id) > 128:
            raise PaperTradingError("invalid_execution_profile", "执行规则 model_id 无效")
        asset_type = str(values["asset_type"] or "").strip()
        if asset_type not in {"stock", "exchange_fund", "otc_fund"}:
            raise PaperTradingError("invalid_execution_profile", "模拟盘仅支持股票、场内基金或场外基金执行规则")
        board_lot_value = values["board_lot"]
        if isinstance(board_lot_value, bool):
            raise PaperTradingError("invalid_execution_profile", "执行规则 board_lot 必须是正整数")
        try:
            board_lot = int(board_lot_value)
        except (TypeError, ValueError) as exc:
            raise PaperTradingError("invalid_execution_profile", "执行规则 board_lot 必须是正整数") from exc
        if board_lot <= 0 or float(board_lot_value) != board_lot:
            raise PaperTradingError("invalid_execution_profile", "执行规则 board_lot 必须是正整数")
        numeric: dict[str, float] = {}
        for key in (
            "commission_rate",
            "minimum_commission",
            "transfer_fee_rate",
            "stamp_duty_rate",
        ):
            try:
                number = Decimal(str(values[key]))
            except (InvalidOperation, KeyError, ValueError) as exc:
                raise PaperTradingError("invalid_execution_profile", f"执行规则 {key} 必须是数字") from exc
            upper = Decimal("1") if key != "minimum_commission" else Decimal("1000000")
            if not number.is_finite() or number < 0 or number > upper:
                raise PaperTradingError("invalid_execution_profile", f"执行规则 {key} 超出允许范围")
            numeric[key] = float(number)
        if asset_type in {"exchange_fund", "otc_fund"} and (
            numeric["transfer_fee_rate"] != 0 or numeric["stamp_duty_rate"] != 0
        ):
            raise PaperTradingError(
                "invalid_execution_profile",
                "基金执行规则不能包含股票过户费或印花税",
            )
        settlement = str(values["settlement"] or "").strip().upper()
        if asset_type == "otc_fund":
            if settlement not in {"NAV", "T+1"}:
                raise PaperTradingError("invalid_execution_profile", "场外基金执行规则仅支持 NAV 结算")
            settlement = "NAV"
        elif settlement != "T+1":
            raise PaperTradingError("invalid_execution_profile", "场内资产只支持 T+1 结算规则")
        result = {
            "model_id": model_id,
            "asset_type": asset_type,
            "board_lot": board_lot,
            **numeric,
            "settlement": settlement,
        }
        if asset_type == "otc_fund":
            result["redemption_fee_rate"] = float(values.get("redemption_fee_rate", 0.005))
            result["subscription_confirmation_days"] = int(values.get("subscription_confirmation_days", 1))
            result["redemption_confirmation_days"] = int(values.get("redemption_confirmation_days", 2))
        return result

    @staticmethod
    def _execution_profile_json(profile: dict[str, Any]) -> str:
        return json.dumps(profile, ensure_ascii=False, sort_keys=True, separators=(",", ":"))

    @staticmethod
    def _stored_execution_profile(order: sqlite3.Row) -> dict[str, Any]:
        keys = set(order.keys())
        raw = order["execution_profile_json"] if "execution_profile_json" in keys else None
        try:
            payload = json.loads(str(raw or "{}"))
        except (TypeError, ValueError, json.JSONDecodeError):
            payload = {}
        return PaperTradingService._execution_profile(payload if isinstance(payload, dict) else {})

    @staticmethod
    def _assert_idempotent_order(
        order: sqlite3.Row,
        *,
        side: str,
        quantity: int,
        order_type: str,
        limit_price: Decimal | None,
        execution_profile: dict[str, Any],
    ) -> None:
        keys = set(order.keys())
        stored_limit = order["limit_price_micros"] if "limit_price_micros" in keys else None
        requested_limit = (
            PaperTradingService._to_micros(limit_price)
            if limit_price is not None
            else None
        )
        if (
            str(order["side"]) != side
            or int(order["quantity"]) != quantity
            or (str(order["order_type"] or "market") if "order_type" in keys else "market") != order_type
            or stored_limit != requested_limit
            or PaperTradingService._stored_execution_profile(order) != execution_profile
        ):
            raise PaperTradingError(
                "idempotency_key_reused",
                "同一 client_order_id 不能用于不同的模拟委托",
                status_code=409,
            )

    @staticmethod
    def _fees(
        gross: Decimal,
        *,
        side: str,
        execution_profile: dict[str, Any],
    ) -> tuple[Decimal, Decimal, Decimal]:
        commission_rate = Decimal(str(execution_profile["commission_rate"]))
        minimum_commission = Decimal(str(execution_profile["minimum_commission"]))
        transfer_fee_rate = Decimal(str(execution_profile["transfer_fee_rate"]))
        stamp_duty_rate = Decimal(str(execution_profile["stamp_duty_rate"]))
        commission = max(
            (gross * commission_rate).quantize(_CENT, rounding=ROUND_HALF_UP),
            minimum_commission,
        )
        transfer_fee = (gross * transfer_fee_rate).quantize(
            _CENT,
            rounding=ROUND_HALF_UP,
        )
        stamp_duty = (
            (gross * stamp_duty_rate).quantize(_CENT, rounding=ROUND_HALF_UP)
            if side == "sell"
            else Decimal("0")
        )
        return commission, transfer_fee, stamp_duty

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
    def _decimal(value: Any) -> Decimal:
        try:
            result = Decimal(str(value))
        except (InvalidOperation, ValueError) as exc:
            raise PaperTradingError("invalid_number", "金额或价格格式无效") from exc
        if not result.is_finite():
            raise PaperTradingError("invalid_number", "金额或价格必须是有限数值")
        return result

    @staticmethod
    def _to_cents(value: Decimal) -> int:
        return int((value.quantize(_CENT, rounding=ROUND_HALF_UP) * 100).to_integral_value())

    @staticmethod
    def _from_cents(value: int) -> float:
        return float((Decimal(value) / 100).quantize(_CENT))

    @staticmethod
    def _to_micros(value: Decimal) -> int:
        return int((value.quantize(_MICRO, rounding=ROUND_HALF_UP) * 1_000_000).to_integral_value())

    @staticmethod
    def _from_micros(value: int) -> float:
        return float((Decimal(value) / 1_000_000).quantize(_MICRO))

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
    def _quote_source(quote: dict[str, Any]) -> str:
        source = quote.get("source")
        if isinstance(source, dict):
            return str(source.get("provider_id") or source.get("vendor") or "finance_pack")
        return str(source or "finance_pack")

    def _resolve_asset_type(
        self,
        *,
        symbol: str,
        asset_type: str | None,
        execution_profile: dict[str, Any] | None,
    ) -> str:
        if execution_profile and execution_profile.get("asset_type"):
            return str(execution_profile["asset_type"]).strip().lower()
        if asset_type is not None:
            normalized = str(asset_type).strip().lower()
            if normalized not in {"stock", "exchange_fund", "otc_fund"}:
                raise PaperTradingError("invalid_asset_type", "不支持的模拟交易资产类型")
            return normalized
        inferrer = getattr(self.market_data, "infer_asset_type", None)
        if callable(inferrer):
            return str(inferrer(symbol))
        return "stock"

    def _acquire_quote(self, symbol: str, *, refresh: bool, asset_type: str) -> dict[str, Any]:
        fn = getattr(self.market_data, "get_live_quote", None)
        if fn is None:
            raise PaperTradingError("quote_unavailable", "行情服务不可用", status_code=503)
        try:
            return fn(symbol, refresh=refresh, asset_type=asset_type)
        except TypeError:
            return fn(symbol, refresh=refresh)

    def _acquire_realtime_quote(self, symbol: str, *, asset_type: str, refresh: bool) -> dict[str, Any]:
        rt_fn = getattr(self.market_data, "get_realtime_quote", None)
        if callable(rt_fn):
            try:
                return rt_fn(symbol, asset_type=asset_type, refresh=refresh)
            except TypeError:
                return rt_fn(symbol, refresh=refresh)
        return self.market_data.get_quote(symbol, refresh=False)

    def _add_trading_days(self, start: date, count: int) -> date:
        current = start
        for _ in range(max(0, int(count))):
            current = self.trading_calendar.next_trading_day(current)
        return current

    def _place_otc_fund_order(
        self,
        *,
        tenant_id: str,
        user_id: str,
        symbol: str,
        side: str,
        quantity: int | None,
        amount: float | int | str | None,
        shares: float | int | str | None,
        client_order_id: str,
        order_type: str,
        execution_profile: dict[str, Any] | None,
    ) -> dict[str, Any]:
        normalized_order_type = str(order_type or "").strip().lower()
        if normalized_order_type in {"market", "limit", ""}:
            normalized_order_type = "nav_subscribe" if side == "buy" else "nav_redeem"
        if normalized_order_type not in {"nav_subscribe", "nav_redeem"}:
            raise PaperTradingError("invalid_order_type", "场外基金仅支持申购（nav_subscribe）或赎回（nav_redeem）")
        profile = (
            self._execution_profile({**_DEFAULT_OTC_FUND_EXECUTION_PROFILE, **execution_profile})
            if execution_profile is not None
            else dict(_DEFAULT_OTC_FUND_EXECUTION_PROFILE)
        )
        raw_amount = amount if amount is not None else (quantity if side == "buy" else None)
        raw_shares = shares if shares is not None else (quantity if side == "sell" else None)
        amount_dec: Decimal | None = None
        shares_dec: Decimal | None = None
        if side == "buy":
            if raw_amount is None or isinstance(raw_amount, bool):
                raise PaperTradingError("invalid_amount", "场外基金申购金额不能为空")
            amount_dec = self._decimal(raw_amount)
            if amount_dec < Decimal("10"):
                raise PaperTradingError("invalid_amount", "场外基金单笔申购金额不能低于 10 元")
        else:
            if raw_shares is None or isinstance(raw_shares, bool):
                raise PaperTradingError("invalid_shares", "场外基金赎回份额不能为空")
            shares_dec = self._decimal(raw_shares)
            if shares_dec <= 0:
                raise PaperTradingError("invalid_shares", "场外基金赎回份额必须大于 0")

        amount_cents = self._to_cents(amount_dec) if amount_dec is not None else 0
        shares_micros = self._to_micros(shares_dec) if shares_dec is not None else 0

        with self._lock, self._connection() as connection:
            account = self._active_account(connection, tenant_id=tenant_id, user_id=user_id)
            existing = connection.execute(
                "SELECT * FROM paper_orders WHERE account_id = ? AND client_order_id = ?",
                (account["account_id"], client_order_id),
            ).fetchone()
            if existing is not None:
                payload = self._order_payload(existing)
                payload["idempotent_replay"] = True
                return payload

        quote = self._acquire_quote(symbol, refresh=True, asset_type="otc_fund")
        nav_price = self._decimal(quote.get("unit_nav") or quote.get("latest_price"))
        if nav_price <= 0:
            raise PaperTradingError("quote_unavailable", "场外基金未返回有效净值")

        trade_moment = self.clock()
        local_moment = self.trading_calendar.localize(trade_moment)
        local_day = local_moment.date()
        if self.trading_calendar.is_trading_day(local_day) and local_moment.time().replace(tzinfo=None) <= time(15, 0):
            trade_date = local_day
        else:
            trade_date = self.trading_calendar.next_trading_day(local_day)
        confirm_days = (
            int(profile.get("subscription_confirmation_days", 1))
            if side == "buy"
            else int(profile.get("redemption_confirmation_days", 2))
        )
        confirm_date = self._add_trading_days(trade_date, confirm_days)
        now = timestamp_iso(trade_moment)

        with self._lock, self._connection() as connection:
            connection.execute("BEGIN IMMEDIATE")
            account = self._active_account(connection, tenant_id=tenant_id, user_id=user_id)
            reserved_cash_cents = 0
            reserved_shares_micros = 0
            if side == "buy":
                avail_cash = self._available_cash_cents(connection, account=account)
                if amount_cents > avail_cash:
                    raise PaperTradingError(
                        "insufficient_cash",
                        "可用现金不足，无法提交场外基金申购单",
                        status_code=409,
                        details={
                            "required": self._from_cents(amount_cents),
                            "available": self._from_cents(avail_cash),
                        },
                    )
                reserved_cash_cents = amount_cents
            else:
                avail_shares_micros = self._available_otc_shares_micros(
                    connection,
                    account_id=str(account["account_id"]),
                    symbol=str(quote["symbol"]),
                    trade_date=trade_date.isoformat(),
                )
                if shares_micros > avail_shares_micros:
                    raise PaperTradingError(
                        "insufficient_position",
                        "可用基金份额不足（部分份额仍在确认锁定期）",
                        status_code=409,
                        details={
                            "requested": self._from_micros(shares_micros),
                            "available": self._from_micros(avail_shares_micros),
                        },
                    )
                reserved_shares_micros = shares_micros

            order_id = generate_ulid()
            connection.execute(
                """
                INSERT INTO paper_orders (
                    order_id, account_id, client_order_id, symbol, security_name, side,
                    quantity, quote_price_micros, fill_price_micros, gross_amount_cents,
                    commission_cents, transfer_fee_cents, stamp_duty_cents,
                    total_fees_cents, cash_effect_cents, realized_pnl_cents,
                    quote_as_of, quote_source, trade_date, status, created_at,
                    order_type, limit_price_micros, matching_engine,
                    reserved_cash_cents, reserved_quantity, updated_at, filled_at,
                    execution_profile_json, asset_type, amount_cents, shares_micros,
                    reserved_shares_micros, confirm_date
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, 0, ?, 0, 0, 0, 0, 0, NULL,
                    ?, ?, ?, 'pending_nav', ?, ?, NULL, 'otc-nav-ledger',
                    ?, 0, ?, NULL, ?, 'otc_fund', ?, ?, ?, ?)
                """,
                (
                    order_id,
                    account["account_id"],
                    client_order_id,
                    str(quote["symbol"]),
                    str(quote["name"]),
                    side,
                    int(amount_cents // 100) if side == "buy" else max(1, int(shares_micros // 1_000_000)),
                    self._to_micros(nav_price),
                    amount_cents if side == "buy" else 0,
                    str(quote.get("as_of") or ""),
                    self._quote_source(quote),
                    trade_date.isoformat(),
                    now,
                    normalized_order_type,
                    reserved_cash_cents,
                    now,
                    self._execution_profile_json(profile),
                    amount_cents if side == "buy" else None,
                    shares_micros if side == "sell" else None,
                    reserved_shares_micros,
                    confirm_date.isoformat(),
                ),
            )
            order = connection.execute(
                "SELECT * FROM paper_orders WHERE order_id = ?",
                (order_id,),
            ).fetchone()
            connection.commit()
            return self._order_payload(order)

    def settle_pending_otc_orders(
        self,
        *,
        tenant_id: str,
        user_id: str,
        refresh: bool = True,
        force_confirm: bool = False,
    ) -> dict[str, Any]:
        trade_moment = self.clock()
        today_iso = self.trading_calendar.trading_date(trade_moment).isoformat()
        now = timestamp_iso(trade_moment)
        with self._lock, self._connection() as connection:
            account = self._active_account(connection, tenant_id=tenant_id, user_id=user_id)
            pending = connection.execute(
                """
                SELECT * FROM paper_orders
                WHERE account_id = ? AND status = 'pending_nav'
                ORDER BY created_at, order_id
                """,
                (account["account_id"],),
            ).fetchall()

        settled: list[dict[str, Any]] = []
        pending_ids: list[str] = []
        errors: list[dict[str, str]] = []
        nav_cache: dict[str, dict[str, Any]] = {}
        for order in pending:
            order_id = str(order["order_id"])
            symbol = str(order["symbol"])
            confirm_date = str(order["confirm_date"] or today_iso)
            if not force_confirm and today_iso < confirm_date:
                pending_ids.append(order_id)
                continue
            effective_available_date = today_iso if (force_confirm and today_iso < confirm_date) else confirm_date
            try:
                quote = nav_cache.get(symbol)
                if quote is None:
                    quote = self._acquire_quote(symbol, refresh=refresh, asset_type="otc_fund")
                    nav_cache[symbol] = quote
                nav_price = self._decimal(quote.get("unit_nav") or quote.get("latest_price"))
                if nav_price <= 0:
                    raise PaperTradingError("quote_unavailable", "场外基金净值无效")
                settled.append(
                    self._confirm_otc_order(
                        tenant_id=tenant_id,
                        user_id=user_id,
                        order_id=order_id,
                        quote=quote,
                        nav_price=nav_price,
                        confirm_date=effective_available_date,
                        now=now,
                    )
                )
            except Exception as exc:  # noqa: BLE001 - One NAV settlement must not cancel the remaining orders.
                record_runtime_failure("paper.settle_order", exc)
                errors.append(
                    {
                        "order_id": order_id,
                        "error": localize_runtime_error(exc, fallback="场外基金净值确认失败。"),
                    }
                )
        return {
            "settled": settled,
            "settled_count": len(settled),
            "pending_order_ids": pending_ids,
            "errors": errors,
        }

    def _confirm_otc_order(
        self,
        *,
        tenant_id: str,
        user_id: str,
        order_id: str,
        quote: dict[str, Any],
        nav_price: Decimal,
        confirm_date: str,
        now: str,
    ) -> dict[str, Any]:
        with self._lock, self._connection() as connection:
            connection.execute("BEGIN IMMEDIATE")
            account = self._active_account(connection, tenant_id=tenant_id, user_id=user_id)
            order = connection.execute(
                "SELECT * FROM paper_orders WHERE account_id = ? AND order_id = ?",
                (account["account_id"], order_id),
            ).fetchone()
            if order is None or str(order["status"]) != "pending_nav":
                raise PaperTradingError("order_not_found", "待确认净值单不存在或已处理", status_code=404)

            side = str(order["side"])
            profile = self._stored_execution_profile(order)
            realized_pnl_cents: int | None = None
            if side == "buy":
                amount_cents = int(order["amount_cents"] or order["reserved_cash_cents"] or 0)
                amount_dec = Decimal(amount_cents) / Decimal("100")
                avail_cash = self._available_cash_cents(connection, account=account, exclude_order_id=order_id)
                if amount_cents > avail_cash:
                    raise PaperTradingError("insufficient_cash", "确认申购时可用现金不足", status_code=409)
                fee_rate = Decimal(str(profile.get("commission_rate", 0.0015)))
                fee_dec = (amount_dec * fee_rate).quantize(_CENT, rounding=ROUND_HALF_UP)
                net_dec = amount_dec - fee_dec
                confirmed_shares = (net_dec / nav_price).quantize(_MICRO, rounding=ROUND_HALF_UP)
                shares_micros = self._to_micros(confirmed_shares)
                unit_cost = (amount_dec / confirmed_shares).quantize(_MICRO, rounding=ROUND_HALF_UP) if confirmed_shares > 0 else nav_price
                next_cash_cents = int(account["cash_cents"]) - amount_cents
                cash_effect_cents = -amount_cents
                gross_cents = self._to_cents(net_dec)
                fee_cents = self._to_cents(fee_dec)
                connection.execute(
                    """
                    INSERT INTO paper_position_lots (
                        lot_id, account_id, source_order_id, symbol, security_name,
                        original_quantity, remaining_quantity, unit_cost_micros,
                        acquired_at, available_date, updated_at,
                        asset_type, original_shares_micros, remaining_shares_micros
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'otc_fund', ?, ?)
                    """,
                    (
                        generate_ulid(),
                        account["account_id"],
                        order_id,
                        str(order["symbol"]),
                        str(order["security_name"]),
                        int(shares_micros // 1_000_000),
                        int(shares_micros // 1_000_000),
                        self._to_micros(unit_cost),
                        now,
                        confirm_date,
                        now,
                        shares_micros,
                        shares_micros,
                    ),
                )
            else:
                shares_micros = int(order["shares_micros"] or order["reserved_shares_micros"] or 0)
                shares_dec = Decimal(shares_micros) / Decimal("1000000")
                lots = connection.execute(
                    """
                    SELECT * FROM paper_position_lots
                    WHERE account_id = ? AND symbol = ? AND COALESCE(remaining_shares_micros, 0) > 0
                    ORDER BY acquired_at ASC, lot_id ASC
                    """,
                    (account["account_id"], str(order["symbol"])),
                ).fetchall()
                total_avail_micros = sum(int(l["remaining_shares_micros"] or 0) for l in lots)
                if shares_micros > total_avail_micros:
                    raise PaperTradingError("insufficient_position", "确认赎回时基金份额不足", status_code=409)
                cost_basis_micros = self._consume_otc_shares(
                    connection,
                    lots=lots,
                    shares_micros=shares_micros,
                    now=now,
                )
                gross_dec = (shares_dec * nav_price).quantize(_CENT, rounding=ROUND_HALF_UP)
                redeem_rate = Decimal(str(profile.get("redemption_fee_rate", 0.005)))
                fee_dec = (gross_dec * redeem_rate).quantize(_CENT, rounding=ROUND_HALF_UP)
                proceeds_dec = gross_dec - fee_dec
                proceeds_cents = self._to_cents(proceeds_dec)
                cost_basis_cents = self._to_cents(Decimal(cost_basis_micros) / Decimal("1000000"))
                realized_pnl_cents = proceeds_cents - cost_basis_cents
                next_cash_cents = int(account["cash_cents"]) + proceeds_cents
                cash_effect_cents = proceeds_cents
                gross_cents = self._to_cents(gross_dec)
                fee_cents = self._to_cents(fee_dec)

            connection.execute(
                """
                UPDATE paper_orders SET
                    quote_price_micros = ?, fill_price_micros = ?,
                    gross_amount_cents = ?, commission_cents = ?, total_fees_cents = ?,
                    cash_effect_cents = ?, realized_pnl_cents = ?,
                    quote_as_of = ?, quote_source = ?, shares_micros = ?,
                    status = 'filled', reserved_cash_cents = 0, reserved_quantity = 0,
                    reserved_shares_micros = 0, updated_at = ?, filled_at = ?
                WHERE order_id = ?
                """,
                (
                    self._to_micros(nav_price),
                    self._to_micros(nav_price),
                    gross_cents,
                    fee_cents,
                    fee_cents,
                    cash_effect_cents,
                    realized_pnl_cents,
                    str(quote.get("as_of") or ""),
                    self._quote_source(quote),
                    shares_micros,
                    now,
                    now,
                    order_id,
                ),
            )
            connection.execute(
                "UPDATE paper_accounts SET cash_cents = ?, updated_at = ? WHERE account_id = ?",
                (next_cash_cents, now, account["account_id"]),
            )
            updated = connection.execute(
                "SELECT * FROM paper_orders WHERE order_id = ?",
                (order_id,),
            ).fetchone()
            connection.commit()
            return self._order_payload(updated)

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
        return max(int(lots_row["shares_micros"]) - int(reserved_row["shares_micros"]), 0)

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
    ) -> list[dict[str, Any]]:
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

    @staticmethod
    def _optional_float(value: Any) -> float | None:
        return parse_bounded_float(value)

    def _validate_tradable_quote(self, quote: dict[str, Any], *, side: str) -> None:
        if quote.get("tradable") is False or quote.get("suspended") is True:
            raise PaperTradingError("security_suspended", "该证券当前停牌或不可交易", status_code=409)
        price = self._decimal(quote.get("latest_price"))
        if price <= 0:
            raise PaperTradingError("invalid_quote", "行情源未返回有效成交价格", status_code=409)
        limit_up = quote.get("limit_up")
        limit_down = quote.get("limit_down")
        if side == "buy" and limit_up is not None and price >= self._decimal(limit_up):
            raise PaperTradingError("price_limit_reached", "证券已触及涨停价，模拟买入不成交", status_code=409)
        if side == "sell" and limit_down is not None and price <= self._decimal(limit_down):
            raise PaperTradingError("price_limit_reached", "证券已触及跌停价，模拟卖出不成交", status_code=409)


__all__ = ["PaperTradingError", "PaperTradingService"]
