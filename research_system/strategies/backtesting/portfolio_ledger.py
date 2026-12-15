from __future__ import annotations

import math
from collections import defaultdict
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import date
from statistics import fmean, pstdev
from typing import Any, Literal, cast

from research_system.strategies.backtesting.adapters import (
    ExchangeExecutionAdapter,
    FeeBreakdown,
    OTCExecutionAdapter,
)
from research_system.strategies.backtesting.instruments import TradableInstrument
from research_system.strategies.errors import StrategyDomainError


def _index_events(events: Iterable[Mapping[str, object]]) -> dict[str, list[dict[str, object]]]:
    by_date: dict[str, list[dict[str, object]]] = defaultdict(list)
    for event in events:
        by_date[str(event["date"])].append(dict(event))
    return by_date


@dataclass
class _TradeBook:
    cash: float
    total_fees: float = field(init=False, default=0.0)
    turnover: float = field(init=False, default=0.0)
    trades: list[dict[str, object]] = field(init=False, default_factory=list)
    curve: list[dict[str, object]] = field(init=False, default_factory=list)

    def record_trade(
        self,
        *,
        instrument: TradableInstrument,
        day: date,
        side: str,
        price: float,
        quantity: float,
        gross: float,
        fees: FeeBreakdown,
        event: dict[str, object],
        order_date: str | None,
    ) -> None:
        self.total_fees += fees.total
        self.turnover += gross
        self.trades.append(
            trade_payload(
                instrument=instrument,
                day=day,
                side=side,
                price=price,
                quantity=quantity,
                gross=gross,
                fees=fees.payload(),
                cash_after=self.cash,
                event=event,
                order_date=order_date,
            )
        )


@dataclass
class _ExchangeLedger(_TradeBook):
    instrument: TradableInstrument
    adapter: ExchangeExecutionAdapter
    quantity: int = field(init=False, default=0)
    last_buy_date: date | None = field(init=False, default=None)

    def execute_at_open(self, day: date, price: float, event: dict[str, object]) -> None:
        side = str(event["side"])
        if side == "buy" and self.quantity == 0:
            quantity = self.adapter.affordable_quantity(self.cash, price)
            if quantity <= 0:
                return
            gross = quantity * price
            fees = self.adapter.fees("buy", gross)
            self.cash -= gross + fees.total
            self.quantity += quantity
            self.last_buy_date = day
        elif (
            side == "sell"
            and self.quantity > 0
            and self.adapter.can_sell(
                last_buy_date=self.last_buy_date,
                trading_date=day,
            )
        ):
            quantity = self.quantity
            gross = quantity * price
            fees = self.adapter.fees("sell", gross)
            self.cash += gross - fees.total
            self.quantity = 0
        else:
            return
        self.record_trade(
            instrument=self.instrument,
            day=day,
            side=side,
            price=price,
            quantity=float(quantity),
            gross=gross,
            fees=fees,
            event=event,
            order_date=None,
        )


def run_exchange_single_asset(
    *,
    instrument: TradableInstrument,
    bars: Sequence[Mapping[str, object]],
    events: Sequence[Mapping[str, object]],
    adapter: ExchangeExecutionAdapter,
    initial_cash: float,
    start_date: date,
    end_date: date,
) -> dict[str, object]:
    by_event = _index_events(events)
    ledger = _ExchangeLedger(float(initial_cash), instrument, adapter)
    pending: Sequence[dict[str, object]] = ()
    for bar in bars:
        day = date.fromisoformat(str(bar["date"]))
        if day < start_date or day > end_date:
            continue
        price = float(cast(str | float, bar["open"]))
        for event in pending:
            ledger.execute_at_open(day, price, event)
        # Signals from this bar can only execute at a later open.
        pending = by_event.get(day.isoformat(), ())
        market_value = ledger.quantity * float(cast(str | float, bar["close"]))
        ledger.curve.append(
            {
                "date": day.isoformat(),
                "equity": round(ledger.cash + market_value, 6),
                "cash": round(ledger.cash, 6),
                "market_value": round(market_value, 6),
            }
        )
    return summarize_ledger(
        initial_cash=initial_cash,
        curve=ledger.curve,
        trades=ledger.trades,
        total_fees=ledger.total_fees,
        turnover=ledger.turnover,
        positions={instrument.code: ledger.quantity},
        adapter={"model_id": adapter.model_id, "board_lot": adapter.board_lot},
    )


@dataclass(frozen=True)
class _Subscription:
    amount: float
    confirm_index: int
    order_date: str
    event: dict[str, object]


@dataclass(frozen=True)
class _Redemption:
    quantity: float
    confirm_index: int
    order_date: str
    event: dict[str, object]


def _parse_signal_ids(values: object) -> Iterable[object]:
    return cast(Iterable[object], values) if values else ()


@dataclass
class _OTCLedger(_TradeBook):
    instrument: TradableInstrument
    adapter: OTCExecutionAdapter
    staged: bool = field(init=False)
    shares: float = field(init=False, default=0.0)
    # Submission of either side requires all earlier orders to be confirmed.
    pending: _Subscription | _Redemption | None = field(init=False, default=None)
    entry: dict[str, object] | None = field(init=False, default=None)
    exit_event: dict[str, object] | None = field(init=False, default=None)
    entry_count: int = field(init=False, default=0)
    total_entries: int = field(init=False, default=0)
    last_entry: int | None = field(init=False, default=None)
    assumptions: list[dict[str, str]] = field(init=False, default_factory=list)

    def __post_init__(self) -> None:
        self.staged = (
            self.adapter.max_position_pct != 100.0
            or self.adapter.entry_tranche_pct != 100.0
            or self.adapter.max_entry_tranches != 1
            or self.adapter.minimum_entry_interval_days != 0
        )

    def confirm_order(self, index: int, day: date, nav: float) -> None:
        order = self.pending
        if order is None or order.confirm_index > index:
            return
        self.pending = None
        if isinstance(order, _Subscription):
            side = "buy"
            gross = float(order.amount)
            fees = self.adapter.subscription_fee(gross)
            quantity = round(max(0.0, gross - fees.total) / nav, 4)
            self.shares += quantity
        else:
            side = "sell"
            quantity = float(order.quantity)
            gross = quantity * nav
            fees = self.adapter.redemption_fee(gross)
            self.cash += gross - fees.total
            self.shares = max(0.0, self.shares - quantity)
            if self.shares <= 1e-12:
                self.entry_count = 0
                self.last_entry = None
        self.record_trade(
            instrument=self.instrument,
            day=day,
            side=side,
            price=nav,
            quantity=quantity,
            gross=gross,
            fees=fees,
            event=order.event,
            order_date=order.order_date,
        )

    def apply_signals(self, events: Sequence[dict[str, object]]) -> None:
        for event in events:
            side = str(event["side"])
            if side == "buy" and not isinstance(self.pending, _Redemption):
                self.entry = event
                self.exit_event = None
            elif side == "sell":
                self.entry = None
                self.exit_event = event

    def can_submit(self, day: str, side: Literal["buy", "sell"], status: object) -> bool:
        if self.adapter.require_open_status and status is None:
            action, label = ("purchase", "申购") if side == "buy" else ("redemption", "赎回")
            if self.adapter.missing_open_status_policy == "block":
                raise StrategyDomainError(
                    f"otc_{action}_status_unavailable",
                    f"场外基金 {day} 缺少历史{label}开放状态，不能可靠执行{label}信号",
                    status_code=409,
                    details={"date": day, "side": side},
                )
            self.assumptions.append(
                {
                    "date": day,
                    "side": side,
                    "assumption": "assumed_open",
                    "reason": f"historical_{action}_status_unavailable",
                }
            )
        return status is not False

    def submit_redemption(self, index: int, day: str, bar: Mapping[str, object]) -> None:
        if self.exit_event is None or self.pending is not None:
            return
        if self.shares > 1e-12 and self.can_submit(day, "sell", bar.get("redemption_open")):
            self.pending = _Redemption(
                self.shares, index + self.adapter.redemption_confirmation_days, day, self.exit_event
            )
            self.exit_event = None

    def entry_amount(self, nav: float) -> float:
        equity = self.cash + self.shares * nav
        maximum = equity * self.adapter.max_position_pct / 100.0
        remaining = max(0.0, maximum - self.shares * nav)
        budget = equity * self.adapter.entry_tranche_pct / 100.0
        return min(self.cash, remaining, budget)

    def attribute_entry(
        self, entry: dict[str, object], gate: Mapping[str, object] | None
    ) -> dict[str, object]:
        event = entry.copy()
        if gate is not None:
            identifiers = [
                gate.get("id"),
                event.get("signal_id"),
                *_parse_signal_ids(event.get("signal_ids")),
            ]
            signal_ids = list(dict.fromkeys(str(value) for value in identifiers if value))
            event.update(
                {
                    "signal_id": signal_ids[0] if signal_ids else None,
                    "signal_ids": signal_ids,
                    "source_report_set_id": gate.get("source_report_set_id"),
                }
            )
        if self.staged:
            event.update(
                {
                    "entry_tranche_index": self.entry_count,
                    "entry_tranche_limit": self.adapter.max_entry_tranches,
                }
            )
        return event

    def submit_subscription(
        self,
        index: int,
        day: str,
        nav: float,
        bar: Mapping[str, object],
        fund_signals: Sequence[dict[str, object]] | None,
    ) -> None:
        gate = select_latest_signal(fund_signals, day) if fund_signals is not None else None
        if fund_signals is not None and (gate is None or str(gate.get("state")) != "ALLOW_BUY"):
            return
        if (
            self.entry is None
            or self.pending is not None
            or self.entry_count >= self.adapter.max_entry_tranches
        ):
            return
        if (
            self.last_entry is not None
            and index - self.last_entry < self.adapter.minimum_entry_interval_days
        ):
            return
        amount = self.entry_amount(nav)
        if amount > 1e-8 and self.can_submit(day, "buy", bar.get("purchase_open")):
            self.entry_count += 1
            self.total_entries += 1
            self.last_entry = index
            event = self.attribute_entry(self.entry, gate)
            self.cash -= amount
            self.pending = _Subscription(
                amount, index + self.adapter.subscription_confirmation_days, day, event
            )
            if self.entry_count >= self.adapter.max_entry_tranches:
                self.entry = None

    def record_close(self, day: str, nav: float) -> None:
        # With no subscription the historical curve serializes sum(()) as integer zero.
        committed = float(self.pending.amount) if isinstance(self.pending, _Subscription) else 0
        market_value = self.shares * nav
        equity = self.cash + committed + market_value
        row: dict[str, object] = {
            "date": day,
            "equity": round(equity, 6),
            "cash": round(self.cash, 6),
            "market_value": round(market_value, 6),
            "pending_confirmation_value": round(committed, 6),
        }
        if self.staged:
            position = committed + market_value
            row.update(
                {
                    "committed_position_value": round(position, 6),
                    "position_weight_pct": round(position / equity * 100.0 if equity > 0 else 0.0, 6),
                }
            )
        self.curve.append(row)

    def adapter_details(self) -> dict[str, object]:
        rules = self.adapter
        details: dict[str, object] = {
            "model_id": rules.model_id,
            "degraded_estimate": rules.degraded_estimate,
            "require_open_status": rules.require_open_status,
            "missing_open_status_policy": rules.missing_open_status_policy,
            "open_status_validation": "order_date_and_side",
            "open_status_assumptions": self.assumptions,
            "subscription_confirmation_days": rules.subscription_confirmation_days,
            "redemption_confirmation_days": rules.redemption_confirmation_days,
        }
        if self.staged:
            details.update(
                {
                    "max_position_pct": rules.max_position_pct,
                    "entry_tranche_pct": rules.entry_tranche_pct,
                    "max_entry_tranches": rules.max_entry_tranches,
                    "minimum_entry_interval_days": rules.minimum_entry_interval_days,
                    "entry_orders_submitted": self.total_entries,
                }
            )
        return details


def run_otc_single_asset(
    *,
    instrument: TradableInstrument,
    bars: Sequence[Mapping[str, object]],
    events: Sequence[Mapping[str, object]],
    fund_signals: Sequence[dict[str, object]] | None = None,
    adapter: OTCExecutionAdapter,
    initial_cash: float,
    start_date: date,
    end_date: date,
) -> dict[str, object]:
    by_event = _index_events(events)
    ledger = _OTCLedger(float(initial_cash), instrument, adapter)
    # Screen the full date range before processing any confirmations.
    period_bars = [
        (day, row)
        for row in bars
        if start_date <= (day := date.fromisoformat(str(row["date"]))) <= end_date
    ]
    actions: Sequence[dict[str, object]] = ()
    for index, (day, bar) in enumerate(period_bars):
        day_text = day.isoformat()
        nav = float(cast(float | str, bar["close"]))
        ledger.confirm_order(index, day, nav)
        ledger.apply_signals(actions)
        ledger.submit_redemption(index, day_text, bar)
        ledger.submit_subscription(index, day_text, nav, bar, fund_signals)
        actions = by_event.get(day_text, ())
        ledger.record_close(day_text, nav)
    return summarize_ledger(
        initial_cash=initial_cash,
        curve=ledger.curve,
        trades=ledger.trades,
        total_fees=ledger.total_fees,
        turnover=ledger.turnover,
        positions={instrument.code: round(ledger.shares, 4)},
        adapter=ledger.adapter_details(),
    )


def _parse_gate(signal: Mapping[str, object] | None) -> str:
    # The original gate closes to new purchases when coverage is absent.
    state = signal.get("state") if signal is not None else None
    return str(state) if state else "BLOCKED"


@dataclass
class _PortfolioDay:
    day: date
    report_id: str | None
    targets: dict[str, float | str]
    fund: Mapping[str, object] | None
    fund_state: str
    triggers: dict[str, dict[str, object]]
    stocks: dict[str, Mapping[str, object] | None]
    stock_states: dict[str, str]
    forced_sell: set[str] = field(init=False, default_factory=set)
    prices: dict[str, float] = field(init=False, default_factory=dict)
    desired: dict[str, int] = field(init=False, default_factory=dict)
    rebalance: bool = field(init=False, default=False)

    @classmethod
    def from_request(
        cls,
        day: date,
        day_text: str,
        symbols: Iterable[str],
        triggers: dict[str, dict[str, object]],
        reports: Sequence[dict[str, object]],
        fund_signals: Sequence[dict[str, object]],
        stock_signals: Mapping[str, Sequence[dict[str, object]]],
    ) -> _PortfolioDay:
        report = select_latest_report(reports, day_text)
        targets: dict[str, float | str] = {}
        report_id = None
        if report is not None:
            weights = report.get("target_weights")
            if weights:
                targets = dict(cast(Mapping[str, float | str], weights))
            report_id = str(report.get("id") or "") or None
        fund = select_latest_signal(fund_signals, day_text)
        fund_state = _parse_gate(fund)
        # Read queued buys first, preserving which invalid signal is reported first.
        stocks: dict[str, Mapping[str, object] | None] = {}
        for symbol, event in triggers.items():
            if event["side"] == "buy":
                stocks[symbol] = select_latest_signal(stock_signals.get(symbol, ()), day_text)
        for symbol in symbols:
            if symbol not in stocks:
                stocks[symbol] = select_latest_signal(stock_signals.get(symbol, ()), day_text)
        stock_states = {symbol: _parse_gate(row) for symbol, row in stocks.items()}
        return cls(day, report_id, targets, fund, fund_state, triggers, stocks, stock_states)

    def trade_event(self, symbol: str, reason: str) -> dict[str, object]:
        return _portfolio_event(
            symbol=symbol,
            technical_event=self.triggers.get(symbol),
            stock_signal=self.stocks[symbol],
            fund_signal=self.fund,
            report_id=self.report_id,
            reason=reason,
        )


@dataclass
class _HoldingsLedger(_TradeBook):
    instruments: Mapping[str, TradableInstrument]
    adapter: ExchangeExecutionAdapter
    max_single_stock_pct: float
    drift_pct_points: float
    positions: dict[str, int] = field(init=False)
    last_buy: dict[str, date | None] = field(init=False)
    active: set[str] = field(init=False, default_factory=set)
    previous_report_id: str | None = field(init=False, default=None)
    previous_fund_state: str = field(init=False, default="BLOCKED")

    def __post_init__(self) -> None:
        self.positions = dict.fromkeys(self.instruments, 0)
        self.last_buy = dict.fromkeys(self.instruments)

    def apply_signals(self, session: _PortfolioDay) -> None:
        session.rebalance = (
            session.report_id != self.previous_report_id
            or session.fund_state != self.previous_fund_state
        )
        for symbol, event in session.triggers.items():
            if event["side"] == "buy":
                if session.fund_state == "ALLOW_BUY" and session.stock_states[symbol] == "ALLOW_BUY":
                    self.active.add(symbol)
                    session.rebalance = True
            else:
                self.active.discard(symbol)
                session.forced_sell.add(symbol)
                session.rebalance = True
        if session.fund_state == "AVOID":
            session.forced_sell.update(s for s, quantity in self.positions.items() if quantity > 0)
        session.forced_sell.update(s for s, state in session.stock_states.items() if state == "AVOID")

    def select_targets(self, session: _PortfolioDay) -> None:
        equity_open = self.cash + sum(
            quantity * session.prices[symbol]
            for symbol, quantity in self.positions.items()
            if symbol in session.prices
        )
        for symbol, price in session.prices.items():
            current = self.positions[symbol]
            stock_state = session.stock_states[symbol]
            if symbol in session.forced_sell:
                desired = 0
            elif (
                session.fund_state == "ALLOW_BUY"
                and stock_state == "ALLOW_BUY"
                and symbol in self.active
            ):
                weight = min(
                    max(0.0, float(session.targets.get(symbol) or 0.0)),
                    self.max_single_stock_pct / 100.0,
                )
                desired = self.adapter.target_quantity(equity_open * weight, price)
            else:
                # WATCH and BLOCKED remove permission to add without forcing a sale.
                desired = current
            session.desired[symbol] = desired
            if equity_open > 0 and current != desired:
                current_weight = current * price / equity_open
                desired_weight = desired * price / equity_open
                if abs(current_weight - desired_weight) * 100 >= self.drift_pct_points:
                    session.rebalance = True

    def sell_excess(self, session: _PortfolioDay, symbol: str) -> None:
        current = self.positions[symbol]
        desired = session.desired[symbol]
        if desired >= current or not self.adapter.can_sell(
            last_buy_date=self.last_buy[symbol],
            trading_date=session.day,
        ):
            return
        quantity = current - desired
        price = session.prices[symbol]
        gross = quantity * price
        fees = self.adapter.fees("sell", gross)
        self.positions[symbol] = desired
        self.cash += gross - fees.total
        reason = (
            "forced_or_rebalance_exit" if symbol in session.forced_sell else "target_weight_rebalance"
        )
        self.record_trade(
            instrument=self.instruments[symbol],
            day=session.day,
            side="sell",
            price=price,
            quantity=float(quantity),
            gross=gross,
            fees=fees,
            event=session.trade_event(symbol, reason),
            order_date=None,
        )

    def buy_shortfall(self, session: _PortfolioDay, symbol: str) -> None:
        current = self.positions[symbol]
        desired = session.desired[symbol]
        if desired <= current:
            return
        price = session.prices[symbol]
        maximum = (desired - current) * price
        quantity = self.adapter.affordable_quantity(self.cash, price, maximum_value=maximum)
        if quantity <= 0:
            return
        gross = quantity * price
        fees = self.adapter.fees("buy", gross)
        self.positions[symbol] += quantity
        self.last_buy[symbol] = session.day
        self.cash -= gross + fees.total
        self.record_trade(
            instrument=self.instruments[symbol],
            day=session.day,
            side="buy",
            price=price,
            quantity=float(quantity),
            gross=gross,
            fees=fees,
            event=session.trade_event(symbol, "technical_entry_or_rebalance"),
            order_date=None,
        )

    def execute_session(
        self, session: _PortfolioDay, day_text: str, quotes: dict[str, Mapping[str, object]]
    ) -> None:
        self.apply_signals(session)
        session.prices = {symbol: float(cast(str | float, row["open"])) for symbol, row in quotes.items()}
        self.select_targets(session)
        if session.rebalance or session.forced_sell:
            # Every sale settles before any buy may use the proceeds.
            symbols = sorted(session.desired)
            for symbol in symbols:
                self.sell_excess(session, symbol)
            for symbol in symbols:
                self.buy_shortfall(session, symbol)
        close_value = self.cash + sum(
            self.positions[symbol] * float(cast(str | float, row["close"])) for symbol, row in quotes.items()
        )
        self.curve.append(
            {
                "date": day_text,
                "equity": round(close_value, 6),
                "cash": round(self.cash, 6),
                "market_value": round(close_value - self.cash, 6),
            }
        )
        self.previous_report_id = session.report_id
        self.previous_fund_state = session.fund_state


def run_holdings_portfolio(
    *,
    instruments: Mapping[str, TradableInstrument],
    bars_by_symbol: Mapping[str, Sequence[Mapping[str, object]]],
    events_by_symbol: Mapping[str, Sequence[Mapping[str, object]]],
    stock_signals: Mapping[str, Sequence[dict[str, object]]],
    fund_signals: Sequence[dict[str, object]],
    report_schedule: Sequence[dict[str, object]],
    adapter: ExchangeExecutionAdapter,
    initial_cash: float,
    start_date: date,
    end_date: date,
    max_single_stock_pct: float,
    drift_pct_points: float,
    fallback_trading_days: Iterable[date] = (),
) -> dict[str, object]:
    bars_index = {
        symbol: {str(row["date"]): row for row in rows} for symbol, rows in bars_by_symbol.items()
    }
    trading_days = sorted(
        {
            day
            for rows in bars_index.values()
            for day in rows
            if start_date.isoformat() <= day <= end_date.isoformat()
        }
    )
    if not trading_days and not instruments:
        trading_days = sorted(
            day.isoformat() for day in fallback_trading_days if start_date <= day <= end_date
        )
    if not trading_days:
        raise StrategyDomainError("market_history_unavailable", "持仓组合在请求区间没有可交易行情")
    event_index = {
        symbol: {str(row["date"]): dict(row) for row in events}
        for symbol, events in events_by_symbol.items()
    }
    ledger = _HoldingsLedger(
        float(initial_cash), instruments, adapter, max_single_stock_pct, drift_pct_points
    )
    pending: dict[str, dict[str, object]] = {}
    for day_text in trading_days:
        day = date.fromisoformat(day_text)
        quotes = {
            symbol: bars_index[symbol][day_text]
            for symbol in instruments
            if day_text in bars_index[symbol]
        }
        if instruments and not quotes:
            continue
        session = _PortfolioDay.from_request(
            day, day_text, instruments, pending, report_schedule, fund_signals, stock_signals
        )
        ledger.execute_session(session, day_text, quotes)
        pending = {
            symbol: event_index[symbol][day_text]
            for symbol in instruments
            if symbol in event_index and day_text in event_index[symbol]
        }
    return summarize_ledger(
        initial_cash=initial_cash,
        curve=ledger.curve,
        trades=ledger.trades,
        total_fees=ledger.total_fees,
        turnover=ledger.turnover,
        positions=ledger.positions,
        adapter={"model_id": adapter.model_id, "board_lot": adapter.board_lot},
    )


def _portfolio_event(
    *,
    symbol: str,
    technical_event: Mapping[str, object] | None,
    stock_signal: Mapping[str, object] | None,
    fund_signal: Mapping[str, object] | None,
    report_id: str | None,
    reason: str,
) -> dict[str, object]:
    identifiers:list[object]=[]
    technical_reason=None
    if technical_event is not None:
        identifiers.append(technical_event.get("signal_id"))
        identifiers.extend(_parse_signal_ids(technical_event.get("signal_ids")))
        technical_reason=technical_event.get("technical_reason")
    identifiers.extend(row.get("id") for row in (stock_signal,fund_signal) if row is not None)
    signal_ids=list(dict.fromkeys(str(value) for value in identifiers if value))
    source=stock_signal.get("source_report_set_id") if stock_signal is not None else None
    return {
        "technical_reason":technical_reason or reason,
        "signal_id":signal_ids[0] if signal_ids else None,
        "signal_ids":signal_ids,
        "source_report_set_id":report_id or source,
        "subject_code":symbol,
    }


def trade_payload(
    *,
    instrument: TradableInstrument,
    day: date,
    side: str,
    price: float,
    quantity: float,
    gross: float,
    fees: dict[str, Any],
    cash_after: float,
    event: dict[str, Any],
    order_date: str | None = None,
) -> dict[str, Any]:
    signal_ids = list(dict.fromkeys(
        str(value)
        for value in [event.get("signal_id"), *(event.get("signal_ids") or [])]
        if value
    ))
    payload = {
        "date": day.isoformat(),
        "order_date": order_date,
        "instrument_id": instrument.instrument_id,
        "symbol": instrument.code,
        "side": side,
        "price": round(price, instrument.price_precision),
        "quantity": round(quantity, instrument.quantity_precision),
        "gross_value": round(gross, 6),
        "fees": fees,
        "cash_after": round(cash_after, 6),
        "signal_id": signal_ids[0] if signal_ids else None,
        "signal_ids": signal_ids,
        "source_report_set_id": event.get("source_report_set_id"),
        "technical_reason": event.get("technical_reason"),
    }
    if event.get("entry_tranche_index") is not None:
        payload["entry_tranche_index"] = int(event["entry_tranche_index"])
        payload["entry_tranche_limit"] = int(event.get("entry_tranche_limit") or 0)
    return payload


def summarize_ledger(
    *,
    initial_cash: float,
    curve: list[dict[str, Any]],
    trades: list[dict[str, Any]],
    total_fees: float,
    turnover: float,
    positions: dict[str, Any],
    adapter: dict[str, Any],
) -> dict[str, Any]:
    if not curve:
        raise StrategyDomainError("backtest_empty_curve", "回测没有形成有效资产曲线")
    final_equity = float(curve[-1]["equity"])
    values = [float(row["equity"]) for row in curve]
    returns = [values[index] / values[index - 1] - 1 for index in range(1, len(values)) if values[index - 1] > 0]
    annualized = (final_equity / initial_cash) ** (252 / max(1, len(values))) - 1 if initial_cash > 0 else 0.0
    volatility = pstdev(returns) * math.sqrt(252) if len(returns) > 1 else 0.0
    sharpe = (fmean(returns) * 252 / volatility) if volatility > 0 else 0.0
    peak = values[0]
    maximum_drawdown = 0.0
    for value in values:
        peak = max(peak, value)
        if peak > 0:
            maximum_drawdown = min(maximum_drawdown, value / peak - 1)
    return {
        "metrics": {
            "initial_cash": round(initial_cash, 6),
            "final_equity": round(final_equity, 6),
            "total_return_pct": round((final_equity / initial_cash - 1) * 100, 6),
            "annualized_return_pct": round(annualized * 100, 6),
            "max_drawdown_pct": round(maximum_drawdown * 100, 6),
            "sharpe": round(sharpe, 6),
            "turnover_pct": round(turnover / initial_cash * 100, 6),
            "total_fees": round(total_fees, 6),
            "trade_count": len(trades),
        },
        "equity_curve": curve,
        "trades": trades,
        "ending_positions": positions,
        "execution_adapter": adapter,
    }


def require_as_of_date(row: Mapping[str, object], source: str) -> str:
    value = row.get("as_of_date")
    if not value:
        raise ValueError(f"{source} missing required as_of_date")
    return str(value)


def select_latest_signal(rows: Sequence[dict[str, object]], day: str) -> dict[str, object] | None:
    latest = max(
        (row for row in rows if str(row["effective_from"]) <= day),
        key=lambda row: (
            require_as_of_date(row, "signal/report"),
            int(cast(int | str, row.get("revision") or 0)),
            str(row["effective_from"]),
        ),
        default=None,
    )
    if latest is None:
        return None
    if latest.get("expires_after") and day > str(latest["expires_after"]):
        return {**latest, "state": "BLOCKED", "expired": True}
    return latest


def select_latest_report(rows: Sequence[dict[str, object]], day: str) -> dict[str, object] | None:
    return max(
        (row for row in rows if str(row["effective_date"]) <= day),
        key=lambda row: (
            require_as_of_date(row, "signal/report"),
            int(cast(int | str, row.get("revision") or 0)),
            str(row["effective_date"]),
        ),
        default=None,
    )


__all__ = [
    "run_exchange_single_asset",
    "run_holdings_portfolio",
    "run_otc_single_asset",
    "select_latest_report",
    "select_latest_signal",
]
