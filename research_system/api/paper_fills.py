"""Record exchange fills and their FIFO cost lots in the account transaction."""

from __future__ import annotations

import sqlite3
from collections.abc import Mapping
from datetime import date, datetime
from decimal import ROUND_HALF_UP, Decimal
from typing import NamedTuple

from research_system.api.paper_accounts import CENT, MICRO, PaperTradingError
from research_system.api.paper_orders import (
    DEFAULT_EXCHANGE_FUND_EXECUTION_PROFILE,
    ExecutionProfile,
    PaperOrderLedger,
)
from research_system.api.trading_calendar import AShareTradingCalendar
from research_system.api.veighna_paper_adapter import PaperMatch
from research_system.common import timestamp_iso
from research_system.runtime import generate_ulid


class ExchangeOrder(NamedTuple):
    tenant_id: str
    user_id: str
    client_order_id: str
    side: str
    quantity: int
    order_type: str
    limit_price: Decimal | None
    profile: ExecutionProfile


class FillAmounts(NamedTuple):
    price: Decimal
    gross: Decimal
    commission: Decimal
    transfer_fee: Decimal
    stamp_duty: Decimal
    fees: Decimal


class TradingDates(NamedTuple):
    now: str
    trade_date: date
    available_date: date


class CashChange(NamedTuple):
    balance: int
    effect: int
    realized: int | None


class PaperFills(PaperOrderLedger):
    trading_calendar: AShareTradingCalendar

    def _parse_exchange_order(
        self,
        *,
        tenant_id: str,
        user_id: str,
        client_order_id: str,
        side: str,
        quantity: int | None,
        order_type: str,
        limit_price: float | str | None,
        execution_profile: Mapping[str, object] | None,
        resolved_asset_type: str,
    ) -> ExchangeOrder:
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
            normalized_profile = DEFAULT_EXCHANGE_FUND_EXECUTION_PROFILE.copy()
        else:
            normalized_profile = self._execution_profile(execution_profile)
        return ExchangeOrder(
            tenant_id,
            user_id,
            client_order_id,
            side,
            normalized_quantity,
            normalized_order_type,
            normalized_limit_price,
            normalized_profile,
        )

    @staticmethod
    def _prior_order(
        connection: sqlite3.Connection,
        account: sqlite3.Row,
        client_order_id: str,
    ) -> sqlite3.Row | None:
        existing: sqlite3.Row | None = connection.execute(
            "SELECT * FROM paper_orders WHERE account_id = ? AND client_order_id = ?",
            (account["account_id"], client_order_id),
        ).fetchone()
        return existing

    def _replay_exchange_order(
        self,
        existing: sqlite3.Row,
        request: ExchangeOrder,
    ) -> dict[str, object]:
        self._assert_idempotent_order(
            existing,
            side=request.side,
            quantity=request.quantity,
            order_type=request.order_type,
            limit_price=request.limit_price,
            execution_profile=request.profile,
        )
        payload = self._order_payload(existing)
        payload["idempotent_replay"] = True
        return payload

    def _fill_amounts(
        self,
        fill_price: Decimal,
        quantity: int,
        side: str,
        profile: ExecutionProfile,
    ) -> FillAmounts:
        gross = (fill_price * quantity).quantize(CENT, rounding=ROUND_HALF_UP)
        commission, transfer_fee, stamp_duty = self._fees(gross, side=side, execution_profile=profile)
        return FillAmounts(
            fill_price,
            gross,
            commission,
            transfer_fee,
            stamp_duty,
            commission + transfer_fee + stamp_duty,
        )

    def _trading_dates(self, moment: datetime) -> TradingDates:
        now = timestamp_iso(moment)
        day = self.trading_calendar.trading_date(moment)
        return TradingDates(now, day, self.trading_calendar.next_trading_day(day))

    def _book_immediate_fill(
        self,
        request: ExchangeOrder,
        quote: Mapping[str, object],
        quote_price: Decimal,
        trade_moment: datetime,
        match: PaperMatch,
        fill_price: Decimal,
    ) -> dict[str, object]:
        amounts = self._fill_amounts(fill_price, request.quantity, request.side, request.profile)
        dates = self._trading_dates(trade_moment)
        with self._lock, self._connection() as connection:
            connection.execute("BEGIN IMMEDIATE")
            account = self._active_account(connection, tenant_id=request.tenant_id, user_id=request.user_id)
            # A competing submit may have filled this key while the quote was in flight.
            existing = self._prior_order(connection, account, request.client_order_id)
            if existing is not None:
                connection.rollback()
                return self._replay_exchange_order(existing, request)
            change = self._apply_immediate_trade(connection, account, request, quote, amounts, dates)
            order_id = generate_ulid()
            self._insert_filled_order(
                connection,
                account,
                order_id,
                request,
                quote,
                quote_price,
                amounts,
                dates,
                match,
                change,
            )
            if request.side == "buy":
                self._insert_exchange_lot(
                    connection,
                    account,
                    order_id,
                    str(quote["symbol"]),
                    str(quote["name"]),
                    request.quantity,
                    request.profile["asset_type"],
                    amounts,
                    dates,
                )
            return self._commit_exchange_fill(connection, account, order_id, change.balance, dates.now)

    def _apply_immediate_trade(
        self,
        connection: sqlite3.Connection,
        account: sqlite3.Row,
        request: ExchangeOrder,
        quote: Mapping[str, object],
        amounts: FillAmounts,
        dates: TradingDates,
    ) -> CashChange:
        board_lot = request.profile["board_lot"]
        if request.side == "buy" and request.quantity % board_lot != 0:
            connection.rollback()
            raise PaperTradingError("invalid_board_lot", f"买入数量必须是 {board_lot} 份的整数倍")
        total_cents = self._to_cents(amounts.gross + amounts.fees)
        if request.side == "buy":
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
            return CashChange(int(account["cash_cents"]) - total_cents, -total_cents, None)
        lots = connection.execute(
            """
                    SELECT * FROM paper_position_lots
                    WHERE account_id = ? AND symbol = ? AND remaining_quantity > 0 AND available_date <= ?
                    ORDER BY acquired_at ASC, lot_id ASC
                    """,
            (account["account_id"], str(quote["symbol"]), dates.trade_date.isoformat()),
        ).fetchall()
        available = self._available_sell_quantity(
            connection,
            account_id=str(account["account_id"]),
            symbol=str(quote["symbol"]),
            trade_date=dates.trade_date.isoformat(),
        )
        if request.quantity > available:
            connection.rollback()
            raise PaperTradingError(
                "insufficient_position",
                "T+1 可卖持仓不足",
                status_code=409,
                details={"requested": request.quantity, "available": available},
            )
        if request.quantity % board_lot != 0 and request.quantity != available:
            connection.rollback()
            raise PaperTradingError(
                "invalid_board_lot",
                f"卖出数量应为 {board_lot} 份整数倍；清仓时允许卖出全部可用零份",
            )
        cost_basis = self._consume_lots(connection, lots=lots, quantity=request.quantity, now=dates.now)
        proceeds = self._to_cents(amounts.gross - amounts.fees)
        realized = proceeds - self._to_cents(Decimal(cost_basis) / Decimal(1_000_000))
        return CashChange(int(account["cash_cents"]) + proceeds, proceeds, realized)

    def _insert_filled_order(
        self,
        connection: sqlite3.Connection,
        account: sqlite3.Row,
        order_id: str,
        request: ExchangeOrder,
        quote: Mapping[str, object],
        quote_price: Decimal,
        amounts: FillAmounts,
        dates: TradingDates,
        match: PaperMatch,
        change: CashChange,
    ) -> None:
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
                request.client_order_id,
                str(quote["symbol"]),
                str(quote["name"]),
                request.side,
                request.quantity,
                self._to_micros(quote_price),
                self._to_micros(amounts.price),
                self._to_cents(amounts.gross),
                self._to_cents(amounts.commission),
                self._to_cents(amounts.transfer_fee),
                self._to_cents(amounts.stamp_duty),
                self._to_cents(amounts.fees),
                change.effect,
                change.realized,
                str(quote.get("as_of") or ""),
                self._quote_source(quote),
                dates.trade_date.isoformat(),
                dates.now,
                request.order_type,
                self._to_micros(request.limit_price) if request.limit_price is not None else None,
                match.engine,
                dates.now,
                dates.now,
                self._execution_profile_json(request.profile),
                request.profile["asset_type"],
                request.quantity * 1_000_000,
            ),
        )

    def _insert_exchange_lot(
        self,
        connection: sqlite3.Connection,
        account: sqlite3.Row,
        order_id: str,
        symbol: str,
        name: str,
        quantity: int,
        asset_type: str,
        amounts: FillAmounts,
        dates: TradingDates,
    ) -> None:
        unit_cost = ((amounts.gross + amounts.fees) / quantity).quantize(MICRO, rounding=ROUND_HALF_UP)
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
                symbol,
                name,
                quantity,
                quantity,
                self._to_micros(unit_cost),
                dates.now,
                dates.available_date.isoformat(),
                dates.now,
                asset_type,
                quantity * 1_000_000,
                quantity * 1_000_000,
            ),
        )

    def _commit_exchange_fill(
        self,
        connection: sqlite3.Connection,
        account: sqlite3.Row,
        order_id: str,
        next_cash_cents: int,
        now: str,
    ) -> dict[str, object]:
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

    @staticmethod
    def _quote_source(quote: Mapping[str, object]) -> str:
        source = quote.get("source")
        if isinstance(source, dict):
            return str(source.get("provider_id") or source.get("vendor") or "finance_pack")
        return str(source or "finance_pack")

    def _place_pending_order(
        self,
        request: ExchangeOrder,
        quote: Mapping[str, object],
        quote_price: Decimal,
        trade_moment: datetime,
        engine: str,
    ) -> dict[str, object]:
        limit_price = request.limit_price
        if request.order_type != "limit" or limit_price is None:
            raise PaperTradingError(
                "market_order_not_filled",
                "市价委托未能由撮合引擎成交",
                status_code=409,
            )
        board_lot = request.profile["board_lot"]
        if request.side == "buy" and request.quantity % board_lot != 0:
            raise PaperTradingError("invalid_board_lot", f"买入数量必须是 {board_lot} 份的整数倍")
        now = timestamp_iso(trade_moment)
        trade_date = self.trading_calendar.trading_date(trade_moment).isoformat()
        with self._lock, self._connection() as connection:
            connection.execute("BEGIN IMMEDIATE")
            account = self._active_account(connection, tenant_id=request.tenant_id, user_id=request.user_id)
            existing = self._prior_order(connection, account, request.client_order_id)
            if existing is not None:
                return self._replay_exchange_order(existing, request)
            reserved_cash, reserved_quantity = self._reserve_limit_order(
                connection,
                account,
                request,
                limit_price,
                quote,
                trade_date,
            )
            order_id = generate_ulid()
            self._insert_limit_order(
                connection,
                account,
                order_id,
                request,
                quote,
                quote_price,
                limit_price,
                engine,
                trade_date,
                now,
                reserved_cash,
                reserved_quantity,
            )
            order = connection.execute(
                "SELECT * FROM paper_orders WHERE order_id = ?",
                (order_id,),
            ).fetchone()
            connection.commit()
            return self._order_payload(order)

    def _reserve_limit_order(
        self,
        connection: sqlite3.Connection,
        account: sqlite3.Row,
        request: ExchangeOrder,
        limit_price: Decimal,
        quote: Mapping[str, object],
        trade_date: str,
    ) -> tuple[int, int]:
        if request.side == "buy":
            gross = (limit_price * request.quantity).quantize(CENT, rounding=ROUND_HALF_UP)
            commission, transfer_fee, stamp_duty = self._fees(
                gross,
                side=request.side,
                execution_profile=request.profile,
            )
            cash = self._to_cents(gross + commission + transfer_fee + stamp_duty)
            available_cash = self._available_cash_cents(connection, account=account)
            if cash > available_cash:
                raise PaperTradingError(
                    "insufficient_cash",
                    "可用资金不足，无法冻结限价委托资金",
                    status_code=409,
                    details={
                        "required": self._from_cents(cash),
                        "available": self._from_cents(available_cash),
                    },
                )
            return cash, 0
        available_quantity = self._available_sell_quantity(
            connection,
            account_id=str(account["account_id"]),
            symbol=str(quote["symbol"]),
            trade_date=trade_date,
        )
        if request.quantity > available_quantity:
            raise PaperTradingError(
                "insufficient_position",
                "T+1 可卖持仓不足，无法冻结限价卖单",
                status_code=409,
                details={"requested": request.quantity, "available": available_quantity},
            )
        board_lot = request.profile["board_lot"]
        if request.quantity % board_lot != 0 and request.quantity != available_quantity:
            raise PaperTradingError(
                "invalid_board_lot",
                f"卖出数量应为 {board_lot} 份整数倍；清仓时允许卖出全部可用零份",
            )
        return 0, request.quantity

    def _insert_limit_order(
        self,
        connection: sqlite3.Connection,
        account: sqlite3.Row,
        order_id: str,
        request: ExchangeOrder,
        quote: Mapping[str, object],
        quote_price: Decimal,
        limit_price: Decimal,
        engine: str,
        trade_date: str,
        now: str,
        reserved_cash_cents: int,
        reserved_quantity: int,
    ) -> None:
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
                request.client_order_id,
                str(quote["symbol"]),
                str(quote["name"]),
                request.side,
                request.quantity,
                self._to_micros(quote_price),
                str(quote.get("as_of") or ""),
                self._quote_source(quote),
                trade_date,
                now,
                request.order_type,
                self._to_micros(limit_price),
                engine,
                reserved_cash_cents,
                reserved_quantity,
                now,
                self._execution_profile_json(request.profile),
                str(request.profile["asset_type"]),
                request.quantity * 1_000_000,
            ),
        )

    def _fill_pending_order(
        self,
        *,
        tenant_id: str,
        user_id: str,
        order_id: str,
        quote: Mapping[str, object],
        fill_price: Decimal,
        trade_moment: datetime,
        engine: str,
    ) -> dict[str, object]:
        dates = self._trading_dates(trade_moment)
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
            profile = self._stored_execution_profile(order)
            amounts = self._fill_amounts(fill_price, quantity, side, profile)
            change = self._apply_pending_trade(
                connection, account, order, order_id, side, quantity, amounts, dates
            )
            if side == "buy":
                self._insert_exchange_lot(
                    connection,
                    account,
                    order_id,
                    str(order["symbol"]),
                    str(order["security_name"]),
                    quantity,
                    profile["asset_type"],
                    amounts,
                    dates,
                )
            self._mark_order_filled(connection, order_id, quote, engine, amounts, change, dates)
            return self._commit_exchange_fill(connection, account, order_id, change.balance, dates.now)

    def _apply_pending_trade(
        self,
        connection: sqlite3.Connection,
        account: sqlite3.Row,
        order: sqlite3.Row,
        order_id: str,
        side: str,
        quantity: int,
        amounts: FillAmounts,
        dates: TradingDates,
    ) -> CashChange:
        total = self._to_cents(amounts.gross + amounts.fees)
        if side == "buy":
            available_cash = self._available_cash_cents(
                connection, account=account, exclude_order_id=order_id
            )
            if total > available_cash:
                raise PaperTradingError(
                    "insufficient_cash",
                    "限价单触发时可用资金不足",
                    status_code=409,
                )
            return CashChange(int(account["cash_cents"]) - total, -total, None)
        lots = connection.execute(
            """
                    SELECT * FROM paper_position_lots
                    WHERE account_id = ? AND symbol = ? AND remaining_quantity > 0
                      AND available_date <= ?
                    ORDER BY acquired_at ASC, lot_id ASC
                    """,
            (account["account_id"], order["symbol"], dates.trade_date.isoformat()),
        ).fetchall()
        available_quantity = self._available_sell_quantity(
            connection,
            account_id=str(account["account_id"]),
            symbol=str(order["symbol"]),
            trade_date=dates.trade_date.isoformat(),
            exclude_order_id=order_id,
        )
        if quantity > available_quantity:
            raise PaperTradingError(
                "insufficient_position",
                "限价单触发时 T+1 可卖持仓不足",
                status_code=409,
            )
        cost = self._consume_lots(connection, lots=lots, quantity=quantity, now=dates.now)
        proceeds = self._to_cents(amounts.gross - amounts.fees)
        realized = proceeds - self._to_cents(Decimal(cost) / Decimal(1_000_000))
        return CashChange(int(account["cash_cents"]) + proceeds, proceeds, realized)

    def _mark_order_filled(
        self,
        connection: sqlite3.Connection,
        order_id: str,
        quote: Mapping[str, object],
        engine: str,
        amounts: FillAmounts,
        change: CashChange,
        dates: TradingDates,
    ) -> None:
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
                self._to_micros(amounts.price),
                self._to_cents(amounts.gross),
                self._to_cents(amounts.commission),
                self._to_cents(amounts.transfer_fee),
                self._to_cents(amounts.stamp_duty),
                self._to_cents(amounts.fees),
                change.effect,
                change.realized,
                str(quote.get("as_of") or ""),
                self._quote_source(quote),
                dates.trade_date.isoformat(),
                engine,
                dates.now,
                dates.now,
                order_id,
            ),
        )
