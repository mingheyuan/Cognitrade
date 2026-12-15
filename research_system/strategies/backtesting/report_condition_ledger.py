"""Daily-close UZI conditions and next-open fills with a locked entry plan."""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from collections.abc import Set as AbstractSet
from copy import deepcopy
from dataclasses import dataclass, field, replace
from datetime import date
from typing import Any, ClassVar, Literal, cast

from research_system.common.numbers import parse_finite_float_with_flags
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


def parse_bar_price(value: object) -> float | None:
    price = parse_finite_float_with_flags(value)
    return price if price is not None and price > 0 else None


def select_signal(rows: Sequence[dict[str, Any]], day: str) -> dict[str, Any] | None:
    return max(
        (row for row in rows if str(row["effective_from"]) <= day),
        key=lambda row: (
            require_as_of_date(row, "report_condition_signal"),
            int(row.get("revision") or 0),
            str(row["effective_from"]),
        ),
        default=None,
    )


@dataclass(frozen=True, slots=True)
class Signal:
    row: Mapping[str, Any]
    plan: ExecutionPlan | None

    @property
    def signal_id(self) -> str:
        return cast(str, self.row["id"])

    def within_window(self, day: str) -> bool:
        expiry = self.row.get("expires_after")
        return expiry is not None and self.row["effective_from"] <= day <= expiry

    def executable(self) -> TradingTerms | None:
        plan = self.plan
        if plan is None or not plan.executable or plan.price_basis_verified is not True:
            return None
        # Only an executable calculation carries numeric sizing and trigger fields.
        # Retain the signed numbers exactly, including integer prices.
        return TradingTerms(
            self,
            plan,
            cast(float, plan.prices.stop),
            cast(float, plan.prices.target),
            cast(float, plan.prices.entry),
            cast(float, plan.original_disclosed_weight_pct),
            cast(float, plan.max_single_stock_pct),
            cast(float, plan.entry_fraction),
        )


@dataclass(frozen=True, slots=True)
class TradingTerms:
    signal: Signal
    plan: ExecutionPlan
    stop: float
    target: float
    entry: float
    disclosed: float
    limit: float
    fraction: float

    @property
    def at_market(self) -> bool:
        return self.plan.entry_price_mode == "next_open_market"

    def allows_trigger(self, closing: float) -> bool:
        if self.at_market:
            return self.stop < closing < self.target
        return self.stop < closing <= self.entry


def allocate_cash(terms: TradingTerms, equity: float) -> float:
    weight = min(terms.disclosed, terms.limit) / 100.0
    return equity * weight * terms.fraction


@dataclass(frozen=True, slots=True)
class Order:
    terms: TradingTerms
    condition: str
    triggered_at: str
    observed_price: float


@dataclass(frozen=True, slots=True)
class BuyOrder(Order):
    side: ClassVar[str] = "buy"
    trigger_equity: float
    budget: float
    rolled_from: str | None


@dataclass(frozen=True, slots=True)
class SellOrder(Order):
    side: ClassVar[str] = "sell"


@dataclass(frozen=True, slots=True)
class Holding:
    quantity: int
    last_buy_date: date
    terms: TradingTerms


@dataclass(frozen=True, slots=True)
class Audit:
    symbol: str
    day: str
    phase: Literal["open", "close"]
    signal: Signal | None
    condition: str
    price: float | None

    def decision(self, status: str, reason: str, **details: object) -> dict[str, object]:
        signal = self.signal
        plan = signal.plan if signal is not None else None
        return {
            "symbol": self.symbol,
            "date": self.day,
            "phase": self.phase,
            "signal_id": signal.row.get("id") if signal is not None else None,
            "effective_from": signal.row.get("effective_from") if signal is not None else None,
            "expires_after": signal.row.get("expires_after") if signal is not None else None,
            "condition": self.condition,
            "status": status,
            "reason": reason,
            "observed_price": self.price,
            "prices": plan.prices.model_dump(exclude_unset=True) if plan is not None else {},
            "source_artifact_id": plan.source_artifact_id if plan is not None else None,
            "source_content_hash": plan.source_content_hash if plan is not None else None,
            "source_field": plan.source_field if plan is not None else None,
            **details,
        }


@dataclass(frozen=True, slots=True)
class Evaluation:
    decision: dict[str, object]
    order: BuyOrder | SellOrder | None


def evaluate_entry(
    symbol: str,
    day: str,
    signal: Signal,
    closing: float,
    equity: float,
    consumed: AbstractSet[str],
) -> Evaluation:
    audit = Audit(symbol, day, "close", signal, "entry", closing)
    terms = signal.executable()
    if terms is None:
        plan = signal.plan
        return Evaluation(
            audit.decision(
                "blocked",
                "report_plan_not_executable",
                errors=list(plan.errors)
                if plan is not None and plan.errors
                else ["report_reference_price_unverified"],
                suggested_collection=plan.suggested_collection if plan is not None else None,
            ),
            None,
        )
    if not terms.plan.entry_permitted:
        reasons = signal.row.get("reasons")
        reason = reasons[0] if reasons else "native_verdict_no_new_entry"
        return Evaluation(audit.decision("not_permitted", reason, native_verdict=terms.plan.native_verdict), None)
    if signal.signal_id in consumed:
        return Evaluation(audit.decision("not_permitted", "plan_first_tranche_consumed"), None)
    if not signal.within_window(day):
        return Evaluation(audit.decision("not_permitted", "entry_permission_expired"), None)
    if terms.at_market:
        audit = replace(audit, condition="factor_entry")
        return Evaluation(audit.decision("not_queued", "next_open_market_evaluated_at_open"), None)
    if closing <= terms.stop:
        return Evaluation(audit.decision("not_triggered", "close_at_or_below_stop"), None)
    if closing > terms.entry:
        return Evaluation(audit.decision("not_triggered", "entry_price_not_reached"), None)
    budget = allocate_cash(terms, equity)
    order = BuyOrder(deepcopy(terms), "entry", day, closing, equity, budget, None)
    return Evaluation(audit.decision("queued", "entry_condition_met", budget=budget), order)


def evaluate_exit(symbol: str, day: str, holding: Holding, closing: float) -> Evaluation:
    terms = holding.terms
    audit = Audit(symbol, day, "close", terms.signal, "exit", closing)
    if closing <= terms.stop:
        condition = "stop"
    elif closing >= terms.target:
        condition = "target"
    else:
        return Evaluation(audit.decision("not_triggered", "exit_conditions_not_met"), None)
    order = SellOrder(deepcopy(terms), condition, day, closing)
    decision = replace(audit, condition=condition).decision("queued", f"{condition}_condition_met")
    return Evaluation(decision, order)


def eligible_entry(terms: TradingTerms, day: str, consumed: AbstractSet[str]) -> bool:
    return bool(
        terms.plan.entry_permitted and terms.signal.signal_id not in consumed and terms.signal.within_window(day)
    )


def renew_buy_order(
    symbol: str,
    day: str,
    order: BuyOrder,
    active: Signal | None,
    consumed: AbstractSet[str],
) -> BuyOrder | dict[str, object]:
    signal = order.terms.signal
    audit = Audit(symbol, day, "open", signal, "entry", None)
    active_id = active.signal_id if active is not None else None
    if active_id == signal.signal_id:
        if signal.within_window(day):
            return order
        return audit.decision(
            "cancelled",
            "entry_plan_expired_or_replaced",
            permission_valid=False,
            active_signal_id=active_id,
        )
    replacement = active.executable() if active is not None else None
    if replacement is None or not eligible_entry(replacement, day, consumed):
        return audit.decision(
            "cancelled",
            "entry_plan_expired_or_replaced",
            permission_valid=signal.within_window(day),
            active_signal_id=active_id,
        )
    if not replacement.allows_trigger(order.observed_price):
        return audit.decision(
            "cancelled",
            "entry_plan_replaced_condition_not_met",
            observed_price=order.observed_price,
            active_signal_id=active_id,
        )
    return replace(
        order,
        terms=deepcopy(replacement),
        rolled_from=signal.signal_id,
        condition="factor_entry" if replacement.at_market else "entry",
        budget=allocate_cash(replacement, order.trigger_equity),
    )


@dataclass(frozen=True, slots=True)
class Fill:
    cash: float
    fee: float
    gross: float
    quantity: int
    trade: dict[str, object]
    decision: dict[str, object]


def roll_details(order: BuyOrder | SellOrder) -> dict[str, str]:
    if isinstance(order, BuyOrder) and order.rolled_from:
        return {"rolled_from_signal_id": order.rolled_from}
    return {}


def book_fills(
    instrument: TradableInstrument,
    day: date,
    order: BuyOrder | SellOrder,
    opening: float,
    quantity: int,
    cash: float,
    adapter: ExchangeExecutionAdapter,
    audit: Audit,
    reason: str,
) -> Fill:
    gross = quantity * opening
    fees = adapter.fees(order.side, gross)
    if order.side == "buy":
        cash -= gross + fees.total
    else:
        cash += gross - fees.total
    signal, plan = order.terms.signal, order.terms.plan
    trade = trade_payload(
        instrument=instrument,
        day=day,
        side=order.side,
        price=opening,
        quantity=quantity,
        gross=gross,
        fees=fees.payload(),
        cash_after=cash,
        order_date=order.triggered_at,
        event={
            "signal_id": signal.signal_id,
            "source_report_set_id": signal.row["source_report_set_id"],
            "technical_reason": order.condition,
        },
    )
    roll = roll_details(order)
    trade.update(
        {
            "condition": order.condition,
            "condition_observed_price": order.observed_price,
            "source_field": plan.source_field,
            "source_artifact_id": plan.source_artifact_id,
            "source_content_hash": plan.source_content_hash,
            "locked_plan_signal_id": signal.signal_id,
            "entry_tranche_index": 1,
            "entry_tranche_limit": 1,
            **roll,
        }
    )
    decision = audit.decision("filled", reason, quantity=quantity, triggered_at=order.triggered_at, **roll)
    return Fill(cash, fees.total, gross, quantity, trade, decision)


@dataclass(slots=True)
class ReportLedger:
    instruments: Mapping[str, TradableInstrument]
    adapter: ExchangeExecutionAdapter
    cash: float
    equity: float
    holdings: dict[str, Holding] = field(init=False, default_factory=dict)
    pending: dict[str, BuyOrder | SellOrder] = field(init=False, default_factory=dict)
    consumed: set[str] = field(init=False, default_factory=set)
    last_close: dict[str, float] = field(init=False, default_factory=dict)
    trades: list[dict[str, object]] = field(init=False, default_factory=list)
    decisions: list[dict[str, object]] = field(init=False, default_factory=list)
    curve: list[dict[str, object]] = field(init=False, default_factory=list)
    fees_total: float = field(init=False, default=0.0)
    turnover: float = field(init=False, default=0.0)

    def apply_fill(
        self,
        symbol: str,
        day: date,
        order: BuyOrder | SellOrder,
        price: float,
        fill: Fill,
        closed_today: set[str],
    ) -> None:
        if isinstance(order, BuyOrder):
            self.holdings[symbol] = Holding(fill.quantity, day, deepcopy(order.terms))
            self.last_close[symbol] = price
            # Cancellation leaves the first tranche available for another trigger.
            self.consumed.add(order.terms.signal.signal_id)
        else:
            del self.holdings[symbol]
            closed_today.add(symbol)
        self.cash = fill.cash
        self.fees_total += fill.fee
        self.turnover += fill.gross
        self.trades.append(fill.trade)
        self.decisions.append(fill.decision)

    def fill_buy(
        self,
        symbol: str,
        day: date,
        order: BuyOrder,
        opening: float,
        audit: Audit,
        reason: str,
        closed_today: set[str],
    ) -> None:
        quantity = self.adapter.affordable_quantity(min(self.cash, order.budget), opening)
        if quantity <= 0:
            if reason == "next_real_open_fill":
                audit = replace(audit, condition="entry")
            self.decisions.append(
                audit.decision(
                    "cancelled",
                    "insufficient_first_tranche_budget",
                    budget=order.budget,
                    cash=self.cash,
                    **roll_details(order),
                )
            )
            return
        fill = book_fills(
            self.instruments[symbol],
            day,
            order,
            opening,
            quantity,
            self.cash,
            self.adapter,
            audit,
            reason,
        )
        self.apply_fill(symbol, day, order, opening, fill, closed_today)

    def open_pending(
        self,
        symbol: str,
        day: date,
        active: Signal | None,
        bar: Mapping[str, Any] | None,
        closed_today: set[str],
    ) -> None:
        order = self.pending[symbol]
        day_text = day.isoformat()
        if isinstance(order, BuyOrder):
            if symbol in self.holdings or symbol in closed_today:
                audit = Audit(symbol, day_text, "open", order.terms.signal, order.condition, None)
                self.decisions.append(audit.decision("cancelled", "position_or_same_day_exit_conflict"))
                del self.pending[symbol]
                return
            renewal = renew_buy_order(symbol, day_text, order, active, self.consumed)
            if isinstance(renewal, dict):
                self.decisions.append(renewal)
                del self.pending[symbol]
                return
            order = renewal
            self.pending[symbol] = order
        opening = parse_bar_price(bar.get("open")) if bar is not None else None
        audit = Audit(symbol, day_text, "open", order.terms.signal, order.condition, opening)
        if opening is None:
            self.decisions.append(audit.decision("waiting", "real_open_unavailable", **roll_details(order)))
            return
        if isinstance(order, BuyOrder):
            # Overnight cancellation audits use the original entry condition, including after a roll.
            if order.terms.stop < opening < order.terms.target:
                self.fill_buy(symbol, day, order, opening, audit, "next_real_open_fill", closed_today)
            else:
                self.decisions.append(
                    replace(audit, condition="entry").decision(
                        "cancelled",
                        "opening_gap_outside_stop_target",
                        **roll_details(order),
                    )
                )
        else:
            holding = self.holdings.get(symbol)
            if holding is None:
                self.decisions.append(audit.decision("waiting", "position_unavailable"))
                return
            if not self.adapter.can_sell(last_buy_date=holding.last_buy_date, trading_date=day):
                self.decisions.append(audit.decision("waiting", "settlement_restriction"))
                return
            fill = book_fills(
                self.instruments[symbol],
                day,
                order,
                opening,
                holding.quantity,
                self.cash,
                self.adapter,
                audit,
                "next_real_open_fill",
            )
            self.apply_fill(symbol, day, order, opening, fill, closed_today)
        del self.pending[symbol]

    def open_market(
        self,
        symbol: str,
        day: date,
        terms: TradingTerms,
        opening: float | None,
        closed_today: set[str],
    ) -> None:
        signal = terms.signal
        audit = Audit(symbol, day.isoformat(), "open", signal, "factor_entry", opening)
        if opening is None:
            self.decisions.append(audit.decision("waiting", "real_open_unavailable"))
            return
        if not terms.stop < opening < terms.target:
            self.decisions.append(audit.decision("cancelled", "opening_gap_outside_stop_target"))
            return
        order_date = str(signal.row.get("as_of_date") or signal.row["effective_from"])
        order = BuyOrder(
            terms, "factor_entry", order_date, opening, self.equity, allocate_cash(terms, self.equity), None
        )
        self.fill_buy(symbol, day, order, opening, audit, "next_open_market_fill", closed_today)

    def mark_positions(self, day: str, closes: Mapping[str, float | None]) -> None:
        for symbol, closing in closes.items():
            if closing is not None:
                self.last_close[symbol] = closing
            elif symbol in self.holdings:
                self.decisions.append(
                    {
                        "symbol": symbol,
                        "date": day,
                        "status": "valuation_carried",
                        "reason": "close_unavailable_condition_not_evaluated",
                    }
                )
        if any(symbol not in self.last_close for symbol in self.holdings):
            raise StrategyDomainError("holding_valuation_unavailable", "已有仓位缺少可审计价格，不能按零估值")
        self.equity = self.cash + sum(
            row.quantity * self.last_close[symbol] for symbol, row in self.holdings.items()
        )
        self.curve.append(
            {
                "date": day,
                "equity": round(self.equity, 6),
                "cash": round(self.cash, 6),
                "market_value": round(self.equity - self.cash, 6),
            }
        )

    def evaluate_close(
        self,
        symbol: str,
        day: str,
        active: Signal | None,
        closing: float | None,
        closed_today: set[str],
    ) -> None:
        holding = self.holdings.get(symbol)
        signal = holding.terms.signal if holding else active
        audit = Audit(symbol, day, "close", signal, "exit" if holding else "entry", closing)
        pending = self.pending.get(symbol)
        if pending is not None:
            audit = replace(audit, signal=pending.terms.signal, condition=pending.condition)
            self.decisions.append(audit.decision("not_evaluated", "order_already_pending"))
        elif symbol in closed_today:
            self.decisions.append(audit.decision("not_evaluated", "same_day_reentry_disabled"))
        elif closing is None:
            self.decisions.append(audit.decision("not_evaluated", "close_unavailable_condition_not_evaluated"))
        elif signal is None:
            self.decisions.append(audit.decision("not_evaluated", "no_effective_report_plan"))
        else:
            evaluation = (
                evaluate_exit(symbol, day, holding, closing)
                if holding is not None
                else evaluate_entry(symbol, day, signal, closing, self.equity, self.consumed)
            )
            self.decisions.append(evaluation.decision)
            if evaluation.order is not None:
                self.pending[symbol] = evaluation.order

    def trade_day(
        self,
        day: date,
        current: Mapping[str, Signal | None],
        bars: Mapping[str, Mapping[str, Any] | None],
    ) -> None:
        closed_today: set[str] = set()
        day_text = day.isoformat()
        # Finite cash is allocated to overnight orders before new market entries.
        for symbol in sorted(self.pending, key=lambda key: (self.pending[key].side != "sell", key)):
            self.open_pending(symbol, day, current[symbol], bars[symbol], closed_today)
        for symbol in sorted(self.instruments):
            if symbol in self.holdings or symbol in closed_today or symbol in self.pending:
                continue
            active = current[symbol]
            terms = active.executable() if active is not None else None
            if terms is not None and terms.at_market and eligible_entry(terms, day_text, self.consumed):
                bar = bars[symbol]
                opening = parse_bar_price(bar.get("open")) if bar is not None else None
                self.open_market(symbol, day, terms, opening, closed_today)
        closes = {
            symbol: parse_bar_price(bar.get("close")) if bar is not None else None for symbol, bar in bars.items()
        }
        self.mark_positions(day_text, closes)
        for symbol in sorted(self.instruments):
            self.evaluate_close(symbol, day_text, current[symbol], closes[symbol], closed_today)

    def result(self, initial_cash: float) -> dict[str, Any]:
        result = summarize_ledger(
            initial_cash=initial_cash,
            curve=self.curve,
            trades=self.trades,
            total_fees=self.fees_total,
            turnover=self.turnover,
            positions={symbol: row.quantity for symbol, row in self.holdings.items()},
            adapter={"model_id": ENGINE_VERSION, "board_lot": self.adapter.board_lot},
        )
        result.update(
            {
                "execution_decisions": self.decisions,
                "consumed_plan_ids": sorted(self.consumed),
                "pending_orders": [
                    {
                        "symbol": symbol,
                        "side": order.side,
                        "condition": order.condition,
                        "signal_id": order.terms.signal.signal_id,
                        "triggered_at": order.triggered_at,
                    }
                    for symbol, order in sorted(self.pending.items())
                ],
                "locked_position_plans": {
                    symbol: row.terms.signal.signal_id for symbol, row in self.holdings.items()
                },
                "execution_limitations": [
                    "daily_close_conditions_next_open_market_fill",
                    "no_intraday_path_simulation",
                    "next_open_market_assumes_report_ready_before_open_live_late_report_defers_to_next_open",
                ],
            }
        )
        return result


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
            {**row, "execution_plan": ExecutionPlan.parse_optional(row.get("execution_plan"))} for row in rows
        ]
        for symbol, rows in stock_signals.items()
    }
    bars = {symbol: {str(row["date"]): row for row in rows} for symbol, rows in bars_by_symbol.items()}
    ledger = ReportLedger(instruments, adapter, float(initial_cash), float(initial_cash))
    for day in trading_dates(start_date, end_date):
        control()
        day_text = day.isoformat()
        current: dict[str, Signal | None] = {}
        for symbol in instruments:
            row = select_signal(signals.get(symbol, ()), day_text)
            current[symbol] = Signal(row, row["execution_plan"]) if row is not None else None
        ledger.trade_day(
            day,
            current,
            {symbol: bars[symbol].get(day_text) if symbol in bars else None for symbol in instruments},
        )
    return ledger.result(initial_cash)
