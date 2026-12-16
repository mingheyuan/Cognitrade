"""Order constraints, execution rules and stored paper order views."""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Mapping
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation
from typing import Any, NotRequired, TypedDict

from research_system.api.paper_accounts import (
    CENT,
    PaperAccountStore,
    PaperTradingError,
)
from research_system.common import timestamp_iso
from research_system.runtime import record_runtime_failure


class ExecutionProfile(TypedDict):
    model_id: str
    asset_type: str
    board_lot: int
    commission_rate: float
    minimum_commission: float
    transfer_fee_rate: float
    stamp_duty_rate: float
    settlement: str
    redemption_fee_rate: NotRequired[float]
    subscription_confirmation_days: NotRequired[int]
    redemption_confirmation_days: NotRequired[int]


_COMMISSION_RATE = Decimal("0.00025")
_MIN_COMMISSION = Decimal(5)
_TRANSFER_FEE_RATE = Decimal("0.00001")
_STAMP_DUTY_RATE = Decimal("0.0005")
DEFAULT_STOCK_EXECUTION_PROFILE: ExecutionProfile = {
    "model_id": "a_stock_default_v1",
    "asset_type": "stock",
    "board_lot": 100,
    "commission_rate": float(_COMMISSION_RATE),
    "minimum_commission": float(_MIN_COMMISSION),
    "transfer_fee_rate": float(_TRANSFER_FEE_RATE),
    "stamp_duty_rate": float(_STAMP_DUTY_RATE),
    "settlement": "T+1",
}
DEFAULT_EXCHANGE_FUND_EXECUTION_PROFILE: ExecutionProfile = {
    "model_id": "exchange_fund_default_v1",
    "asset_type": "exchange_fund",
    "board_lot": 100,
    "commission_rate": float(_COMMISSION_RATE),
    "minimum_commission": float(_MIN_COMMISSION),
    "transfer_fee_rate": 0.0,
    "stamp_duty_rate": 0.0,
    "settlement": "T+1",
}
DEFAULT_OTC_FUND_EXECUTION_PROFILE: ExecutionProfile = {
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


def _parse_charges(values: Mapping[str, Any], asset_type: str) -> dict[str, float]:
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
            raise PaperTradingError(
                "invalid_execution_profile", f"执行规则 {key} 必须是数字"
            ) from exc
        upper = Decimal(1) if key != "minimum_commission" else Decimal(1000000)
        if not number.is_finite() or number < 0 or number > upper:
            raise PaperTradingError(
                "invalid_execution_profile", f"执行规则 {key} 超出允许范围"
            )
        numeric[key] = float(number)
    if asset_type in {"exchange_fund", "otc_fund"} and (
        numeric["transfer_fee_rate"] != 0 or numeric["stamp_duty_rate"] != 0
    ):
        raise PaperTradingError(
            "invalid_execution_profile",
            "基金执行规则不能包含股票过户费或印花税",
        )
    return numeric


def _merge_profile_defaults(supplied: Mapping[str, Any]) -> Mapping[str, Any]:
    raw_asset_type = str(
        supplied.get("asset_type") or DEFAULT_STOCK_EXECUTION_PROFILE["asset_type"]
    ).strip()
    defaults = (
        DEFAULT_OTC_FUND_EXECUTION_PROFILE
        if raw_asset_type == "otc_fund"
        else (
            DEFAULT_EXCHANGE_FUND_EXECUTION_PROFILE
            if raw_asset_type == "exchange_fund"
            else DEFAULT_STOCK_EXECUTION_PROFILE
        )
    )
    allowed_keys = (
        set(defaults)
        | set(DEFAULT_STOCK_EXECUTION_PROFILE)
        | {
            "redemption_fee_rate",
            "subscription_confirmation_days",
            "redemption_confirmation_days",
        }
    )
    unknown = set(supplied) - allowed_keys
    if unknown:
        raise PaperTradingError(
            "invalid_execution_profile",
            f"模拟交易执行规则包含未知字段：{', '.join(sorted(unknown))}",
        )
    return {**defaults, **supplied}


class PaperOrderLedger(PaperAccountStore):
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
            account = self._active_account(
                connection, tenant_id=tenant_id, user_id=user_id
            )
            rows = connection.execute(
                "SELECT * FROM paper_orders WHERE account_id = ? ORDER BY created_at DESC LIMIT ? OFFSET ?",
                (account["account_id"], normalized_limit, normalized_offset),
            ).fetchall()
            return [self._order_payload(row) for row in rows]

    def count_orders(self, *, tenant_id: str, user_id: str) -> int:
        with self._lock, self._connection() as connection:
            account = self._active_account(
                connection, tenant_id=tenant_id, user_id=user_id
            )
            row = connection.execute(
                "SELECT COUNT(*) AS count FROM paper_orders WHERE account_id = ?",
                (account["account_id"],),
            ).fetchone()
            return int(row["count"])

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
            account = self._active_account(
                connection, tenant_id=tenant_id, user_id=user_id
            )
            order = connection.execute(
                "SELECT * FROM paper_orders WHERE account_id = ? AND order_id = ?",
                (account["account_id"], str(order_id)),
            ).fetchone()
            if order is None:
                raise PaperTradingError(
                    "order_not_found", "未找到指定模拟委托", status_code=404
                )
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

    @staticmethod
    def _order_payload(order: sqlite3.Row) -> dict[str, object]:
        realized = order["realized_pnl_cents"]
        keys = set(order.keys())
        limit_price_micros = (
            order["limit_price_micros"] if "limit_price_micros" in keys else None
        )
        asset_type = (
            str(order["asset_type"] or "stock") if "asset_type" in keys else "stock"
        )
        shares_micros = order["shares_micros"] if "shares_micros" in keys else None
        amount_cents = order["amount_cents"] if "amount_cents" in keys else None
        confirm_date = (
            str(order["confirm_date"] or "") if "confirm_date" in keys else ""
        )
        return {
            "order_id": str(order["order_id"]),
            "client_order_id": str(order["client_order_id"]),
            "symbol": str(order["symbol"]),
            "name": str(order["security_name"]),
            "asset_type": asset_type,
            "side": str(order["side"]),
            "order_type": str(order["order_type"] or "market")
            if "order_type" in keys
            else "market",
            "limit_price": (
                PaperOrderLedger._from_micros(int(limit_price_micros))
                if limit_price_micros is not None
                else None
            ),
            "quantity": int(order["quantity"]),
            "amount": (
                PaperOrderLedger._from_cents(int(amount_cents))
                if amount_cents is not None
                else None
            ),
            "shares": (
                PaperOrderLedger._from_micros(int(shares_micros))
                if shares_micros is not None
                else None
            ),
            "confirm_date": confirm_date,
            "quote_price": PaperOrderLedger._from_micros(
                int(order["quote_price_micros"])
            ),
            "fill_price": PaperOrderLedger._from_micros(
                int(order["fill_price_micros"])
            ),
            "gross_amount": PaperOrderLedger._from_cents(
                int(order["gross_amount_cents"])
            ),
            "fees": {
                "commission": PaperOrderLedger._from_cents(
                    int(order["commission_cents"])
                ),
                "transfer_fee": PaperOrderLedger._from_cents(
                    int(order["transfer_fee_cents"])
                ),
                "stamp_duty": PaperOrderLedger._from_cents(
                    int(order["stamp_duty_cents"])
                ),
                "total": PaperOrderLedger._from_cents(int(order["total_fees_cents"])),
            },
            "execution_profile": PaperOrderLedger._stored_execution_profile(order),
            "cash_effect": PaperOrderLedger._from_cents(
                int(order["cash_effect_cents"])
            ),
            "realized_pnl": PaperOrderLedger._from_cents(int(realized))
            if realized is not None
            else None,
            "quote_as_of": str(order["quote_as_of"] or ""),
            "quote_source": str(order["quote_source"] or ""),
            **PaperOrderLedger._stored_order_status(order, keys),
        }

    @staticmethod
    def _stored_order_status(order: sqlite3.Row, keys: set[str]) -> dict[str, object]:
        return {
            "trade_date": str(order["trade_date"] or "")
            if "trade_date" in keys
            else "",
            "status": str(order["status"]),
            "matching_engine": (
                str(order["matching_engine"] or "cognitrade-compatible")
                if "matching_engine" in keys
                else "cognitrade-compatible"
            ),
            "reserved_cash": (
                PaperOrderLedger._from_cents(int(order["reserved_cash_cents"] or 0))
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
                else (
                    str(order["created_at"]) if str(order["status"]) == "filled" else ""
                )
            ),
            "idempotent_replay": False,
        }

    @staticmethod
    def _execution_profile(payload: Mapping[str, Any] | None) -> ExecutionProfile:
        supplied = dict(payload) if payload else {}
        values = _merge_profile_defaults(supplied)
        model_id = str(values["model_id"] or "").strip()
        if not model_id or len(model_id) > 128:
            raise PaperTradingError(
                "invalid_execution_profile", "执行规则 model_id 无效"
            )
        asset_type = str(values["asset_type"] or "").strip()
        if asset_type not in {"stock", "exchange_fund", "otc_fund"}:
            raise PaperTradingError(
                "invalid_execution_profile",
                "模拟盘仅支持股票、场内基金或场外基金执行规则",
            )
        board_lot_value = values["board_lot"]
        if isinstance(board_lot_value, bool):
            raise PaperTradingError(
                "invalid_execution_profile", "执行规则 board_lot 必须是正整数"
            )
        try:
            board_lot = int(board_lot_value)
        except (TypeError, ValueError) as exc:
            raise PaperTradingError(
                "invalid_execution_profile", "执行规则 board_lot 必须是正整数"
            ) from exc
        if board_lot <= 0 or float(board_lot_value) != board_lot:
            raise PaperTradingError(
                "invalid_execution_profile", "执行规则 board_lot 必须是正整数"
            )
        numeric = _parse_charges(values, asset_type)
        settlement = str(values["settlement"] or "").strip().upper()
        if asset_type == "otc_fund":
            if settlement not in {"NAV", "T+1"}:
                raise PaperTradingError(
                    "invalid_execution_profile", "场外基金执行规则仅支持 NAV 结算"
                )
            settlement = "NAV"
        elif settlement != "T+1":
            raise PaperTradingError(
                "invalid_execution_profile", "场内资产只支持 T+1 结算规则"
            )
        result: ExecutionProfile = {
            "model_id": model_id,
            "asset_type": asset_type,
            "board_lot": board_lot,
            "commission_rate": numeric["commission_rate"],
            "minimum_commission": numeric["minimum_commission"],
            "transfer_fee_rate": numeric["transfer_fee_rate"],
            "stamp_duty_rate": numeric["stamp_duty_rate"],
            "settlement": settlement,
        }
        if asset_type == "otc_fund":
            result["redemption_fee_rate"] = float(
                values.get("redemption_fee_rate", 0.005)
            )
            result["subscription_confirmation_days"] = int(
                values.get("subscription_confirmation_days", 1)
            )
            result["redemption_confirmation_days"] = int(
                values.get("redemption_confirmation_days", 2)
            )
        return result

    @staticmethod
    def _execution_profile_json(profile: ExecutionProfile) -> str:
        return json.dumps(
            profile, ensure_ascii=False, sort_keys=True, separators=(",", ":")
        )

    @staticmethod
    def _stored_execution_profile(order: sqlite3.Row) -> ExecutionProfile:
        keys = set(order.keys())
        raw = (
            order["execution_profile_json"]
            if "execution_profile_json" in keys
            else None
        )
        try:
            payload = json.loads(str(raw or "{}"))
        except (TypeError, ValueError) as exc:
            # Historical orders without readable rules used the default stock profile.
            record_runtime_failure("paper.read_execution_profile", exc)
            payload = None
        return PaperOrderLedger._execution_profile(
            payload if isinstance(payload, dict) else None
        )

    @staticmethod
    def _assert_idempotent_order(
        order: sqlite3.Row,
        *,
        side: str,
        quantity: int,
        order_type: str,
        limit_price: Decimal | None,
        execution_profile: ExecutionProfile,
    ) -> None:
        keys = set(order.keys())
        stored_limit = (
            order["limit_price_micros"] if "limit_price_micros" in keys else None
        )
        requested_limit = (
            PaperOrderLedger._to_micros(limit_price)
            if limit_price is not None
            else None
        )
        if (
            str(order["side"]) != side
            or int(order["quantity"]) != quantity
            or (
                str(order["order_type"] or "market")
                if "order_type" in keys
                else "market"
            )
            != order_type
            or stored_limit != requested_limit
            or PaperOrderLedger._stored_execution_profile(order) != execution_profile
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
        execution_profile: ExecutionProfile,
    ) -> tuple[Decimal, Decimal, Decimal]:
        commission_rate = Decimal(str(execution_profile["commission_rate"]))
        minimum_commission = Decimal(str(execution_profile["minimum_commission"]))
        transfer_fee_rate = Decimal(str(execution_profile["transfer_fee_rate"]))
        stamp_duty_rate = Decimal(str(execution_profile["stamp_duty_rate"]))
        commission = max(
            (gross * commission_rate).quantize(CENT, rounding=ROUND_HALF_UP),
            minimum_commission,
        )
        transfer_fee = (gross * transfer_fee_rate).quantize(
            CENT,
            rounding=ROUND_HALF_UP,
        )
        stamp_duty = (
            (gross * stamp_duty_rate).quantize(CENT, rounding=ROUND_HALF_UP)
            if side == "sell"
            else Decimal(0)
        )
        return commission, transfer_fee, stamp_duty
