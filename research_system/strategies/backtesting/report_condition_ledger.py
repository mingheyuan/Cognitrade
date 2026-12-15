"""Daily-close UZI conditions and next-open fills with a locked entry plan."""

from __future__ import annotations

import math
from collections.abc import Callable
from copy import deepcopy
from datetime import date
from typing import Any, NotRequired, TypedDict

from research_system.contracts.execution_plan import ExecutionPlan
from research_system.strategies.backtesting.adapters import ExchangeExecutionAdapter
from research_system.strategies.backtesting.instruments import TradableInstrument
from research_system.strategies.backtesting.portfolio_ledger import (
    require_as_of_date,
    summarize_ledger,
    trade_payload,
)
from research_system.strategies.errors import StrategyDomainError
from research_system.strategies.trading_calendar import trading_dates

ENGINE_VERSION = "report-conditions-daily-close-next-open-v1"


def _price(value: Any) -> float | None:
    try:
        value = float(value)
    except (TypeError, ValueError):
        return None
    return value if math.isfinite(value) and value > 0 else None


def select_signal(rows: list[dict[str, Any]], day: str) -> dict[str, Any] | None:
    return max(
        (row for row in rows if str(row["effective_from"]) <= day),
        key=lambda row: (
            require_as_of_date(row, "report_condition_signal"),
            int(row.get("revision") or 0),
            str(row["effective_from"]),
        ),
        default=None,
    )


class EntrySignal(TypedDict):
    execution_plan: ExecutionPlan | None
    effective_from: str
    expires_after: NotRequired[str | None]


def _entry_valid(signal: EntrySignal | None, day: str) -> bool:
    if signal is None:
        return False
    plan = signal["execution_plan"]
    expiry = signal.get("expires_after")
    return bool(
        plan is not None
        and plan.entry_permitted
        and plan.price_basis_verified is True
        and expiry is not None
        and signal["effective_from"] <= day <= expiry
    )


def run_report_conditions(
    *,
    instruments: dict[str, TradableInstrument],
    bars_by_symbol: dict[str, list[dict[str, Any]]],
    stock_signals: dict[str, list[dict[str, Any]]],
    adapter: ExchangeExecutionAdapter,
    initial_cash: float,
    start_date: date,
    end_date: date,
    control: Callable[[], None] = lambda: None,
) -> dict[str, Any]:
    signals = {
        symbol: [
            {**row, "execution_plan": ExecutionPlan.parse_optional(row.get("execution_plan"))}
            for row in rows
        ]
        for symbol, rows in stock_signals.items()
    }
    bars = {
        symbol: {str(row["date"]): row for row in rows}
        for symbol, rows in bars_by_symbol.items()
    }
    cash = float(initial_cash)
    latest_equity = float(initial_cash)
    holdings: dict[str, dict[str, Any]] = {}
    pending: dict[str, dict[str, Any]] = {}
    consumed: set[str] = set()
    last_close: dict[str, float] = {}
    trades: list[dict[str, Any]] = []
    decisions: list[dict[str, Any]] = []
    curve: list[dict[str, Any]] = []
    fees_total = turnover = 0.0

    def record_decision(
        *,
        symbol: str,
        day: str,
        signal: dict[str, Any] | None,
        status: str,
        reason: str,
        phase: str = "close",
        condition: str = "entry",
        observed_price: float | None = None,
        **details: Any,
    ) -> None:
        """Keep one compact condition audit, never another copy of raw report data."""
        plan = signal["execution_plan"] if signal is not None else None
        decisions.append(
            {
                "symbol": symbol,
                "date": day,
                "phase": phase,
                "signal_id": signal.get("id") if signal is not None else None,
                "effective_from": signal.get("effective_from") if signal is not None else None,
                "expires_after": signal.get("expires_after") if signal is not None else None,
                "condition": condition,
                "status": status,
                "reason": reason,
                "observed_price": observed_price,
                "prices": plan.prices.model_dump(exclude_unset=True) if plan is not None else {},
                "source_artifact_id": plan.source_artifact_id if plan is not None else None,
                "source_content_hash": plan.source_content_hash if plan is not None else None,
                "source_field": plan.source_field if plan is not None else None,
                **details,
            }
        )

    for day in trading_dates(start_date, end_date):
        control()
        day_text = day.isoformat()
        current_signals = {
            symbol: select_signal(signals.get(symbol, []), day_text)
            for symbol in instruments
        }
        closed_today: set[str] = set()
        # Stable ordering and sells first make finite-cash allocation reproducible:
        # 1) pending sells -> 2) overnight pending buys -> 3) Option-A next_open_market buys.
        for symbol in sorted(
            pending, key=lambda key: (pending[key]["side"] != "sell", key)
        ):
            order = pending[symbol]
            signal = order["signal"]
            plan = signal["execution_plan"]
            side = order["side"]
            rolled_from = order.get("rolled_from_signal_id")
            if side == "buy":
                if symbol in holdings or symbol in closed_today:
                    record_decision(
                        symbol=symbol,
                        day=day_text,
                        signal=signal,
                        phase="open",
                        condition=order["condition"],
                        status="cancelled",
                        reason="position_or_same_day_exit_conflict",
                    )
                    del pending[symbol]
                    continue
                active = current_signals[symbol]
                active_id = active["id"] if active is not None else None
                if active_id != signal["id"]:
                    active_plan = active["execution_plan"] if active is not None else None
                    if (
                        active_plan is None
                        or not _entry_valid(active, day_text)
                        or active_id in consumed
                        or not active_plan.executable
                    ):
                        record_decision(
                            symbol=symbol,
                            day=day_text,
                            signal=signal,
                            phase="open",
                            status="cancelled",
                            reason="entry_plan_expired_or_replaced",
                            permission_valid=_entry_valid(signal, day_text),
                            active_signal_id=active_id,
                        )
                        del pending[symbol]
                        continue
                    trigger_close = _price(order.get("observed_price"))
                    new_prices = active_plan.prices
                    new_mode = active_plan.entry_price_mode
                    if new_mode == "next_open_market":
                        cond_ok = bool(
                            trigger_close is not None
                            and new_prices.stop < trigger_close < new_prices.target
                        )
                    else:
                        cond_ok = bool(
                            trigger_close is not None
                            and new_prices.stop < trigger_close <= new_prices.entry
                        )
                    if not cond_ok:
                        record_decision(
                            symbol=symbol,
                            day=day_text,
                            signal=signal,
                            phase="open",
                            status="cancelled",
                            reason="entry_plan_replaced_condition_not_met",
                            observed_price=trigger_close,
                            active_signal_id=active_id,
                        )
                        del pending[symbol]
                        continue
                    rolled_from = signal["id"]
                    signal = deepcopy(active)
                    plan = signal["execution_plan"]
                    new_weight = (
                        min(
                            plan.original_disclosed_weight_pct,
                            plan.max_single_stock_pct,
                        )
                        / 100.0
                    )
                    order["signal"] = signal
                    order["rolled_from_signal_id"] = rolled_from
                    order["condition"] = "factor_entry" if new_mode == "next_open_market" else "entry"
                    order["budget"] = (
                        float(order.get("trigger_equity", latest_equity))
                        * new_weight
                        * plan.entry_fraction
                    )
                elif not _entry_valid(signal, day_text):
                    record_decision(
                        symbol=symbol,
                        day=day_text,
                        signal=signal,
                        phase="open",
                        status="cancelled",
                        reason="entry_plan_expired_or_replaced",
                        permission_valid=False,
                        active_signal_id=active_id,
                    )
                    del pending[symbol]
                    continue
            opening = _price(bars.get(symbol, {}).get(day_text, {}).get("open"))
            if opening is None:
                record_decision(
                    symbol=symbol,
                    day=day_text,
                    signal=signal,
                    phase="open",
                    condition=order["condition"],
                    status="waiting",
                    reason="real_open_unavailable",
                    **({"rolled_from_signal_id": rolled_from} if rolled_from else {}),
                )
                continue
            if side == "buy":
                if not plan.prices.stop < opening < plan.prices.target:
                    record_decision(
                        symbol=symbol,
                        day=day_text,
                        signal=signal,
                        phase="open",
                        status="cancelled",
                        reason="opening_gap_outside_stop_target",
                        observed_price=opening,
                        **({"rolled_from_signal_id": rolled_from} if rolled_from else {}),
                    )
                    del pending[symbol]
                    continue
                quantity = adapter.affordable_quantity(
                    min(cash, order["budget"]), opening
                )
                if quantity <= 0:
                    record_decision(
                        symbol=symbol,
                        day=day_text,
                        signal=signal,
                        phase="open",
                        status="cancelled",
                        reason="insufficient_first_tranche_budget",
                        observed_price=opening,
                        budget=order["budget"],
                        cash=cash,
                        **({"rolled_from_signal_id": rolled_from} if rolled_from else {}),
                    )
                    del pending[symbol]
                    continue
                gross = quantity * opening
                fees = adapter.fees(side, gross)
                cash -= gross + fees.total
                holdings[symbol] = {
                    "quantity": quantity,
                    "last_buy_date": day,
                    "signal": deepcopy(signal),
                    "entry_budget": order["budget"],
                }
                last_close[symbol] = opening
                # Only a completed first tranche consumes the plan. A cancelled
                # order may trigger again at a later valid close, never at this open.
                consumed.add(signal["id"])
            else:
                holding = holdings.get(symbol)
                if not holding or not adapter.can_sell(
                    last_buy_date=holding["last_buy_date"], trading_date=day
                ):
                    record_decision(
                        symbol=symbol,
                        day=day_text,
                        signal=signal,
                        phase="open",
                        condition=order["condition"],
                        status="waiting",
                        reason="position_unavailable"
                        if not holding
                        else "settlement_restriction",
                        observed_price=opening,
                    )
                    continue
                quantity = holding["quantity"]
                gross = quantity * opening
                fees = adapter.fees(side, gross)
                cash += gross - fees.total
                del holdings[symbol]
                closed_today.add(symbol)
            fees_total += fees.total
            turnover += gross
            trade = trade_payload(
                instrument=instruments[symbol],
                day=day,
                side=side,
                price=opening,
                quantity=quantity,
                gross=gross,
                fees=fees.payload(),
                cash_after=cash,
                order_date=order["triggered_at"],
                event={
                    "signal_id": signal["id"],
                    "source_report_set_id": signal["source_report_set_id"],
                    "technical_reason": order["condition"],
                },
            )
            trade.update(
                {
                    "condition": order["condition"],
                    "condition_observed_price": order["observed_price"],
                    "source_field": plan.source_field,
                    "source_artifact_id": plan.source_artifact_id,
                    "source_content_hash": plan.source_content_hash,
                    "locked_plan_signal_id": signal["id"],
                    "entry_tranche_index": 1,
                    "entry_tranche_limit": 1,
                    **({"rolled_from_signal_id": rolled_from} if rolled_from else {}),
                }
            )
            trades.append(trade)
            record_decision(
                symbol=symbol,
                day=day_text,
                signal=signal,
                phase="open",
                condition=order["condition"],
                status="filled",
                reason="next_real_open_fill",
                observed_price=opening,
                quantity=quantity,
                triggered_at=order["triggered_at"],
                **({"rolled_from_signal_id": rolled_from} if rolled_from else {}),
            )
            del pending[symbol]

        # Option-A next_open_market entries execute at active T+1 open after sells
        # and overnight pending buys, sorted deterministically by symbol code.
        for symbol in sorted(instruments):
            if symbol in holdings or symbol in closed_today or symbol in pending:
                continue
            signal = current_signals[symbol]
            if not signal:
                continue
            plan = signal["execution_plan"]
            if plan is None or plan.entry_price_mode != "next_open_market":
                continue
            if (
                not plan.executable
                or plan.price_basis_verified is not True
                or not plan.entry_permitted
                or signal["id"] in consumed
                or not _entry_valid(signal, day_text)
            ):
                continue
            opening = _price(bars.get(symbol, {}).get(day_text, {}).get("open"))
            if opening is None:
                record_decision(
                    symbol=symbol,
                    day=day_text,
                    signal=signal,
                    phase="open",
                    condition="factor_entry",
                    status="waiting",
                    reason="real_open_unavailable",
                )
                continue
            prices = plan.prices
            if not prices.stop < opening < prices.target:
                record_decision(
                    symbol=symbol,
                    day=day_text,
                    signal=signal,
                    phase="open",
                    condition="factor_entry",
                    status="cancelled",
                    reason="opening_gap_outside_stop_target",
                    observed_price=opening,
                )
                continue
            weight = (
                min(
                    plan.original_disclosed_weight_pct,
                    plan.max_single_stock_pct,
                )
                / 100.0
            )
            budget = latest_equity * weight * plan.entry_fraction
            quantity = adapter.affordable_quantity(min(cash, budget), opening)
            if quantity <= 0:
                record_decision(
                    symbol=symbol,
                    day=day_text,
                    signal=signal,
                    phase="open",
                    condition="factor_entry",
                    status="cancelled",
                    reason="insufficient_first_tranche_budget",
                    observed_price=opening,
                    budget=budget,
                    cash=cash,
                )
                continue
            gross = quantity * opening
            fees = adapter.fees("buy", gross)
            cash -= gross + fees.total
            holdings[symbol] = {
                "quantity": quantity,
                "last_buy_date": day,
                "signal": deepcopy(signal),
                "entry_budget": budget,
            }
            last_close[symbol] = opening
            consumed.add(signal["id"])
            fees_total += fees.total
            turnover += gross
            order_date = str(signal.get("as_of_date") or signal["effective_from"])
            trade = trade_payload(
                instrument=instruments[symbol],
                day=day,
                side="buy",
                price=opening,
                quantity=quantity,
                gross=gross,
                fees=fees.payload(),
                cash_after=cash,
                order_date=order_date,
                event={
                    "signal_id": signal["id"],
                    "source_report_set_id": signal["source_report_set_id"],
                    "technical_reason": "factor_entry",
                },
            )
            trade.update(
                {
                    "condition": "factor_entry",
                    "condition_observed_price": opening,
                    "source_field": plan.source_field,
                    "source_artifact_id": plan.source_artifact_id,
                    "source_content_hash": plan.source_content_hash,
                    "locked_plan_signal_id": signal["id"],
                    "entry_tranche_index": 1,
                    "entry_tranche_limit": 1,
                }
            )
            trades.append(trade)
            record_decision(
                symbol=symbol,
                day=day_text,
                signal=signal,
                phase="open",
                condition="factor_entry",
                status="filled",
                reason="next_open_market_fill",
                observed_price=opening,
                quantity=quantity,
                triggered_at=order_date,
            )

        for symbol in instruments:
            closing = _price(bars.get(symbol, {}).get(day_text, {}).get("close"))
            if closing is not None:
                last_close[symbol] = closing
            elif symbol in holdings:
                decisions.append(
                    {
                        "symbol": symbol,
                        "date": day_text,
                        "status": "valuation_carried",
                        "reason": "close_unavailable_condition_not_evaluated",
                    }
                )
        if any(symbol not in last_close for symbol in holdings):
            raise StrategyDomainError(
                "holding_valuation_unavailable", "已有仓位缺少可审计价格，不能按零估值"
            )
        equity = cash + sum(
            row["quantity"] * last_close[symbol] for symbol, row in holdings.items()
        )
        latest_equity = equity
        curve.append(
            {
                "date": day_text,
                "equity": round(equity, 6),
                "cash": round(cash, 6),
                "market_value": round(equity - cash, 6),
            }
        )

        for symbol in sorted(instruments):
            closing = _price(bars.get(symbol, {}).get(day_text, {}).get("close"))
            holding = holdings.get(symbol)
            signal = holding["signal"] if holding else current_signals[symbol]
            audit = {
                "symbol": symbol,
                "day": day_text,
                "signal": signal,
                "observed_price": closing,
                "condition": "exit" if holding else "entry",
            }
            if symbol in pending:
                record_decision(
                    **{
                        **audit,
                        "signal": pending[symbol]["signal"],
                        "condition": pending[symbol]["condition"],
                    },
                    status="not_evaluated",
                    reason="order_already_pending",
                )
                continue
            if symbol in closed_today:
                record_decision(
                    **audit, status="not_evaluated", reason="same_day_reentry_disabled"
                )
                continue
            if closing is None:
                record_decision(
                    **audit,
                    status="not_evaluated",
                    reason="close_unavailable_condition_not_evaluated",
                )
                continue
            if not signal:
                record_decision(
                    **audit, status="not_evaluated", reason="no_effective_report_plan"
                )
                continue
            plan = signal["execution_plan"]
            if holding:
                prices = plan.prices
                condition = (
                    "stop"
                    if closing <= prices.stop
                    else "target"
                    if closing >= prices.target
                    else None
                )
                if condition:
                    pending[symbol] = {
                        "side": "sell",
                        "signal": deepcopy(signal),
                        "condition": condition,
                        "triggered_at": day_text,
                        "observed_price": closing,
                    }
                    record_decision(
                        **{**audit, "condition": condition},
                        status="queued",
                        reason=f"{condition}_condition_met",
                    )
                else:
                    record_decision(
                        **audit,
                        status="not_triggered",
                        reason="exit_conditions_not_met",
                    )
            elif (
                plan is None
                or not plan.executable
                or plan.price_basis_verified is not True
            ):
                record_decision(
                    **audit,
                    status="blocked",
                    reason="report_plan_not_executable",
                    errors=list(plan.errors) if plan is not None and plan.errors else ["report_reference_price_unverified"],
                    suggested_collection=plan.suggested_collection if plan is not None else None,
                )
            elif not plan.entry_permitted:
                record_decision(
                    **audit,
                    status="not_permitted",
                    reason=(signal.get("reasons") or ["native_verdict_no_new_entry"])[0],
                    native_verdict=plan.native_verdict,
                )
            elif signal["id"] in consumed:
                record_decision(
                    **audit,
                    status="not_permitted",
                    reason="plan_first_tranche_consumed",
                )
            elif not _entry_valid(signal, day_text):
                record_decision(
                    **audit, status="not_permitted", reason="entry_permission_expired"
                )
            else:
                prices = plan.prices
                entry_price_mode = plan.entry_price_mode
                if entry_price_mode == "next_open_market":
                    record_decision(
                        **{**audit, "condition": "factor_entry"},
                        status="not_queued",
                        reason="next_open_market_evaluated_at_open",
                    )
                elif closing <= prices.stop:
                    record_decision(
                        **audit, status="not_triggered", reason="close_at_or_below_stop"
                    )
                elif closing > prices.entry:
                    record_decision(
                        **audit,
                        status="not_triggered",
                        reason="entry_price_not_reached",
                    )
                else:
                    weight = (
                        min(
                            plan.original_disclosed_weight_pct,
                            plan.max_single_stock_pct,
                        )
                        / 100.0
                    )
                    pending[symbol] = {
                        "side": "buy",
                        "signal": deepcopy(signal),
                        "condition": "entry",
                        "triggered_at": day_text,
                        "observed_price": closing,
                        "trigger_equity": equity,
                        "budget": equity * weight * plan.entry_fraction,
                    }
                    record_decision(
                        **audit,
                        status="queued",
                        reason="entry_condition_met",
                        budget=pending[symbol]["budget"],
                    )
    result = summarize_ledger(
        initial_cash=initial_cash,
        curve=curve,
        trades=trades,
        total_fees=fees_total,
        turnover=turnover,
        positions={symbol: row["quantity"] for symbol, row in holdings.items()},
        adapter={"model_id": ENGINE_VERSION, "board_lot": adapter.board_lot},
    )
    result.update(
        {
            "execution_decisions": decisions,
            "consumed_plan_ids": sorted(consumed),
            "pending_orders": [
                {
                    "symbol": symbol,
                    "side": row["side"],
                    "condition": row["condition"],
                    "signal_id": row["signal"]["id"],
                    "triggered_at": row["triggered_at"],
                }
                for symbol, row in sorted(pending.items())
            ],
            "locked_position_plans": {
                symbol: row["signal"]["id"] for symbol, row in holdings.items()
            },
            "execution_limitations": [
                "daily_close_conditions_next_open_market_fill",
                "no_intraday_path_simulation",
                "next_open_market_assumes_report_ready_before_open_live_late_report_defers_to_next_open",
            ],
        }
    )
    return result
