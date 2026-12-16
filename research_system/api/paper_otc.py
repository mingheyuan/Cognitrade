"""OTC fund instructions and NAV settlement in an open paper account transaction."""

from __future__ import annotations

import sqlite3
from collections.abc import Mapping
from datetime import date
from decimal import ROUND_HALF_UP, Decimal
from typing import NamedTuple

from research_system.api.paper_accounts import CENT, MICRO, PaperTradingError
from research_system.api.paper_fills import PaperFills
from research_system.api.paper_orders import (
    DEFAULT_OTC_FUND_EXECUTION_PROFILE,
    ExecutionProfile,
)
from research_system.runtime import generate_ulid


class FundInstruction(NamedTuple):
    client_order_id: str
    side: str
    order_type: str
    profile: ExecutionProfile
    amount_cents: int
    shares_micros: int


class _Settlement(NamedTuple):
    next_cash_cents: int
    gross_cents: int
    fee_cents: int
    cash_effect_cents: int
    realized_pnl_cents: int | None
    shares_micros: int


def parse_fund_instruction(
    ledger: PaperFills,
    *,
    client_order_id: str,
    side: str,
    order_type: str,
    quantity: int | None,
    amount: float | str | None,
    shares: float | str | None,
    execution_profile: Mapping[str, object] | None,
) -> FundInstruction:
    normalized_order_type = str(order_type or "").strip().lower()
    if normalized_order_type in {"market", "limit", ""}:
        normalized_order_type = "nav_subscribe" if side == "buy" else "nav_redeem"
    if normalized_order_type not in {"nav_subscribe", "nav_redeem"}:
        raise PaperTradingError(
            "invalid_order_type", "场外基金仅支持申购（nav_subscribe）或赎回（nav_redeem）"
        )
    profile = (
        ledger._execution_profile({**DEFAULT_OTC_FUND_EXECUTION_PROFILE, **execution_profile})
        if execution_profile is not None
        else DEFAULT_OTC_FUND_EXECUTION_PROFILE.copy()
    )
    if side == "buy":
        raw_amount = amount if amount is not None else quantity
        if raw_amount is None or isinstance(raw_amount, bool):
            raise PaperTradingError("invalid_amount", "场外基金申购金额不能为空")
        amount_dec = ledger._decimal(raw_amount)
        if amount_dec < Decimal(10):
            raise PaperTradingError("invalid_amount", "场外基金单笔申购金额不能低于 10 元")
        return FundInstruction(
            client_order_id, side, normalized_order_type, profile, ledger._to_cents(amount_dec), 0
        )
    raw_shares = shares if shares is not None else quantity
    if raw_shares is None or isinstance(raw_shares, bool):
        raise PaperTradingError("invalid_shares", "场外基金赎回份额不能为空")
    shares_dec = ledger._decimal(raw_shares)
    if shares_dec <= 0:
        raise PaperTradingError("invalid_shares", "场外基金赎回份额必须大于 0")
    return FundInstruction(
        client_order_id, side, normalized_order_type, profile, 0, ledger._to_micros(shares_dec)
    )


class FundOrderBook:
    """Use one account and connection for the duration of a single write transaction."""

    def __init__(self, ledger: PaperFills, connection: sqlite3.Connection, account: sqlite3.Row) -> None:
        self.ledger = ledger
        self.connection = connection
        self.account = account

    def _reserve(
        self,
        instruction: FundInstruction,
        quote: Mapping[str, object],
        trade_date: date,
    ) -> tuple[int, int]:
        if instruction.side == "buy":
            avail_cash = self.ledger._available_cash_cents(self.connection, account=self.account)
            if instruction.amount_cents > avail_cash:
                raise PaperTradingError(
                    "insufficient_cash",
                    "可用现金不足，无法提交场外基金申购单",
                    status_code=409,
                    details={
                        "required": self.ledger._from_cents(instruction.amount_cents),
                        "available": self.ledger._from_cents(avail_cash),
                    },
                )
            return instruction.amount_cents, 0
        available = self.ledger._available_otc_shares_micros(
            self.connection,
            account_id=str(self.account["account_id"]),
            symbol=str(quote["symbol"]),
            trade_date=trade_date.isoformat(),
        )
        if instruction.shares_micros > available:
            raise PaperTradingError(
                "insufficient_position",
                "可用基金份额不足（部分份额仍在确认锁定期）",
                status_code=409,
                details={
                    "requested": self.ledger._from_micros(instruction.shares_micros),
                    "available": self.ledger._from_micros(available),
                },
            )
        return 0, instruction.shares_micros

    def submit(
        self,
        instruction: FundInstruction,
        quote: Mapping[str, object],
        nav_price: Decimal,
        trade_date: date,
        confirm_date: date,
        now: str,
    ) -> dict[str, object]:
        reserved_cash_cents, reserved_shares_micros = self._reserve(instruction, quote, trade_date)
        order_id = generate_ulid()
        self.connection.execute(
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
                self.account["account_id"],
                instruction.client_order_id,
                str(quote["symbol"]),
                str(quote["name"]),
                instruction.side,
                int(instruction.amount_cents // 100)
                if instruction.side == "buy"
                else max(1, int(instruction.shares_micros // 1_000_000)),
                self.ledger._to_micros(nav_price),
                instruction.amount_cents if instruction.side == "buy" else 0,
                str(quote.get("as_of") or ""),
                self.ledger._quote_source(quote),
                trade_date.isoformat(),
                now,
                instruction.order_type,
                reserved_cash_cents,
                now,
                self.ledger._execution_profile_json(instruction.profile),
                instruction.amount_cents if instruction.side == "buy" else None,
                instruction.shares_micros if instruction.side == "sell" else None,
                reserved_shares_micros,
                confirm_date.isoformat(),
            ),
        )
        return self._read_order(order_id)

    def _read_order(self, order_id: str) -> dict[str, object]:
        order = self.connection.execute(
            "SELECT * FROM paper_orders WHERE order_id = ?",
            (order_id,),
        ).fetchone()
        self.connection.commit()
        return self.ledger._order_payload(order)

    def confirm(
        self,
        order_id: str,
        quote: Mapping[str, object],
        nav_price: Decimal,
        confirm_date: str,
        now: str,
    ) -> dict[str, object]:
        order = self.connection.execute(
            "SELECT * FROM paper_orders WHERE account_id = ? AND order_id = ?",
            (self.account["account_id"], order_id),
        ).fetchone()
        if order is None or str(order["status"]) != "pending_nav":
            raise PaperTradingError("order_not_found", "待确认净值单不存在或已处理", status_code=404)
        side = str(order["side"])
        profile = self.ledger._stored_execution_profile(order)
        if side == "buy":
            settlement = self._subscribe(order, order_id, profile, nav_price, confirm_date, now)
        else:
            settlement = self._redeem(order, profile, nav_price, now)
        self.connection.execute(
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
                self.ledger._to_micros(nav_price),
                self.ledger._to_micros(nav_price),
                settlement.gross_cents,
                settlement.fee_cents,
                settlement.fee_cents,
                settlement.cash_effect_cents,
                settlement.realized_pnl_cents,
                str(quote.get("as_of") or ""),
                self.ledger._quote_source(quote),
                settlement.shares_micros,
                now,
                now,
                order_id,
            ),
        )
        self.connection.execute(
            "UPDATE paper_accounts SET cash_cents = ?, updated_at = ? WHERE account_id = ?",
            (settlement.next_cash_cents, now, self.account["account_id"]),
        )

        return self._read_order(order_id)

    def _subscribe(
        self,
        order: sqlite3.Row,
        order_id: str,
        profile: ExecutionProfile,
        nav_price: Decimal,
        confirm_date: str,
        now: str,
    ) -> _Settlement:
        amount_cents = int(order["amount_cents"] or order["reserved_cash_cents"] or 0)
        amount_dec = Decimal(amount_cents) / Decimal(100)
        avail_cash = self.ledger._available_cash_cents(
            self.connection, account=self.account, exclude_order_id=order_id
        )
        if amount_cents > avail_cash:
            raise PaperTradingError("insufficient_cash", "确认申购时可用现金不足", status_code=409)
        fee_rate = Decimal(str(profile["commission_rate"]))
        fee_dec = (amount_dec * fee_rate).quantize(CENT, rounding=ROUND_HALF_UP)
        net_dec = amount_dec - fee_dec
        confirmed_shares = (net_dec / nav_price).quantize(MICRO, rounding=ROUND_HALF_UP)
        shares_micros = self.ledger._to_micros(confirmed_shares)
        unit_cost = (
            (amount_dec / confirmed_shares).quantize(MICRO, rounding=ROUND_HALF_UP)
            if confirmed_shares > 0
            else nav_price
        )
        next_cash_cents = int(self.account["cash_cents"]) - amount_cents
        cash_effect_cents = -amount_cents
        gross_cents = self.ledger._to_cents(net_dec)
        fee_cents = self.ledger._to_cents(fee_dec)
        self.connection.execute(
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
                self.account["account_id"],
                order_id,
                str(order["symbol"]),
                str(order["security_name"]),
                int(shares_micros // 1_000_000),
                int(shares_micros // 1_000_000),
                self.ledger._to_micros(unit_cost),
                now,
                confirm_date,
                now,
                shares_micros,
                shares_micros,
            ),
        )
        return _Settlement(
            next_cash_cents, gross_cents, fee_cents, cash_effect_cents, None, shares_micros
        )

    def _redeem(
        self,
        order: sqlite3.Row,
        profile: ExecutionProfile,
        nav_price: Decimal,
        now: str,
    ) -> _Settlement:
        shares_micros = int(order["shares_micros"] or order["reserved_shares_micros"] or 0)
        shares_dec = Decimal(shares_micros) / Decimal(1000000)
        lots = self.connection.execute(
            """
                    SELECT * FROM paper_position_lots
                    WHERE account_id = ? AND symbol = ? AND COALESCE(remaining_shares_micros, 0) > 0
                    ORDER BY acquired_at ASC, lot_id ASC
                    """,
            (self.account["account_id"], str(order["symbol"])),
        ).fetchall()
        total_avail_micros = sum(int(lot["remaining_shares_micros"]) for lot in lots)
        if shares_micros > total_avail_micros:
            raise PaperTradingError("insufficient_position", "确认赎回时基金份额不足", status_code=409)
        cost_basis_micros = self.ledger._consume_otc_shares(
            self.connection,
            lots=lots,
            shares_micros=shares_micros,
            now=now,
        )
        gross_dec = (shares_dec * nav_price).quantize(CENT, rounding=ROUND_HALF_UP)
        redeem_rate = Decimal(str(profile.get("redemption_fee_rate", 0.005)))
        fee_dec = (gross_dec * redeem_rate).quantize(CENT, rounding=ROUND_HALF_UP)
        proceeds_dec = gross_dec - fee_dec
        proceeds_cents = self.ledger._to_cents(proceeds_dec)
        cost_basis_cents = self.ledger._to_cents(Decimal(cost_basis_micros) / Decimal(1000000))
        realized_pnl_cents = proceeds_cents - cost_basis_cents
        next_cash_cents = int(self.account["cash_cents"]) + proceeds_cents
        cash_effect_cents = proceeds_cents
        gross_cents = self.ledger._to_cents(gross_dec)
        fee_cents = self.ledger._to_cents(fee_dec)

        return _Settlement(
            next_cash_cents, gross_cents, fee_cents, cash_effect_cents, realized_pnl_cents, shares_micros
        )
