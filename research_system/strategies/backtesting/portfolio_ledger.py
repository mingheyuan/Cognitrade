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
    bars: Sequence[Mapping[str, str | float]],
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
        price = float(bar["open"])
        for event in pending:
            ledger.execute_at_open(day, price, event)
        # Signals from this bar can only execute at a later open.
        pending = by_event.get(day.isoformat(), ())
        market_value = ledger.quantity * float(bar["close"])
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
        fund_signals: list[dict[str, Any]] | None,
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
    fund_signals: list[dict[str, Any]] | None = None,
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


def run_holdings_portfolio(
    *,
    instruments: dict[str, TradableInstrument],
    bars_by_symbol: dict[str, list[dict[str, Any]]],
    events_by_symbol: dict[str, list[dict[str, Any]]],
    stock_signals: dict[str, list[dict[str, Any]]],
    fund_signals: list[dict[str, Any]],
    report_schedule: list[dict[str, Any]],
    adapter: ExchangeExecutionAdapter,
    initial_cash: float,
    start_date: date,
    end_date: date,
    max_single_stock_pct: float,
    drift_pct_points: float,
    fallback_trading_days: Iterable[date] = (),
) -> dict[str, Any]:
    bars_index = {
        symbol: {str(row["date"]): row for row in rows}
        for symbol, rows in bars_by_symbol.items()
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
            day.isoformat()
            for day in fallback_trading_days
            if start_date <= day <= end_date
        )
    if not trading_days:
        raise StrategyDomainError("market_history_unavailable", "持仓组合在请求区间没有可交易行情")
    event_index = {
        symbol: {str(row["date"]): dict(row) for row in events}
        for symbol, events in events_by_symbol.items()
    }
    cash = float(initial_cash)
    positions = {symbol: 0 for symbol in instruments}
    last_buy: dict[str, date | None] = {symbol: None for symbol in instruments}
    technical_active = {symbol: False for symbol in instruments}
    pending_events: dict[str, dict[str, Any]] = {}
    trades: list[dict[str, Any]] = []
    curve: list[dict[str, Any]] = []
    total_fees = 0.0
    turnover = 0.0
    previous_report_id: str | None = None
    previous_fund_state = "BLOCKED"
    for day_text in trading_days:
        day = date.fromisoformat(day_text)
        available_symbols = [symbol for symbol in instruments if day_text in bars_index[symbol]]
        if instruments and not available_symbols:
            continue
        current_report = select_latest_report(report_schedule, day_text)
        targets = dict((current_report or {}).get("target_weights") or {})
        report_id = str((current_report or {}).get("id") or "") or None
        fund_signal = select_latest_signal(fund_signals, day_text)
        fund_state = str((fund_signal or {}).get("state") or "BLOCKED")
        report_changed = report_id != previous_report_id
        fund_changed = fund_state != previous_fund_state
        forced_sell: set[str] = set()
        trigger_events: dict[str, dict[str, Any]] = {}
        rebalance_event = report_changed or fund_changed

        for symbol, event in list(pending_events.items()):
            trigger_events[symbol] = event
            if event["side"] == "buy":
                current_stock = select_latest_signal(stock_signals.get(symbol, []), day_text)
                if fund_state == "ALLOW_BUY" and str((current_stock or {}).get("state")) == "ALLOW_BUY":
                    technical_active[symbol] = True
                    rebalance_event = True
            else:
                technical_active[symbol] = False
                forced_sell.add(symbol)
                rebalance_event = True
        pending_events = {}

        current_stock_signals = {
            symbol: select_latest_signal(stock_signals.get(symbol, []), day_text)
            for symbol in instruments
        }
        if fund_state == "AVOID":
            forced_sell.update(symbol for symbol, quantity in positions.items() if quantity > 0)
        for symbol, signal in current_stock_signals.items():
            if str((signal or {}).get("state") or "BLOCKED") == "AVOID":
                forced_sell.add(symbol)

        open_prices = {
            symbol: float(bars_index[symbol][day_text]["open"])
            for symbol in available_symbols
        }
        equity_open = cash + sum(
            positions[symbol] * open_prices.get(symbol, 0.0) for symbol in positions
        )
        desired_quantities: dict[str, int] = {}
        for symbol, instrument in instruments.items():
            if symbol not in open_prices:
                continue
            current_quantity = positions[symbol]
            stock_state = str((current_stock_signals[symbol] or {}).get("state") or "BLOCKED")
            if symbol in forced_sell:
                desired = 0
            elif fund_state == "ALLOW_BUY" and stock_state == "ALLOW_BUY" and technical_active[symbol]:
                target_weight = min(
                    max(0.0, float(targets.get(symbol) or 0.0)),
                    max_single_stock_pct / 100.0,
                )
                desired = adapter.target_quantity(equity_open * target_weight, open_prices[symbol])
            else:
                # WATCH/BLOCKED remove permission to add, but do not manufacture
                # a data-failure sale. Existing risk/technical exits still apply.
                desired = current_quantity
            desired_quantities[symbol] = desired
            if equity_open > 0 and current_quantity != desired:
                current_weight = current_quantity * open_prices[symbol] / equity_open
                desired_weight = desired * open_prices[symbol] / equity_open
                if abs(current_weight - desired_weight) * 100 >= drift_pct_points:
                    rebalance_event = True

        if rebalance_event or forced_sell:
            # Sell before buying so target weights never borrow against unsettled cash.
            for symbol in sorted(desired_quantities):
                current = positions[symbol]
                desired = desired_quantities[symbol]
                if desired >= current or not adapter.can_sell(last_buy_date=last_buy[symbol], trading_date=day):
                    continue
                quantity = current - desired
                gross = quantity * open_prices[symbol]
                fees = adapter.fees("sell", gross)
                positions[symbol] = desired
                cash += gross - fees.total
                total_fees += fees.total
                turnover += gross
                event = _portfolio_event(
                    symbol=symbol,
                    technical_event=trigger_events.get(symbol),
                    stock_signal=current_stock_signals[symbol],
                    fund_signal=fund_signal,
                    report_id=report_id,
                    reason="forced_or_rebalance_exit" if symbol in forced_sell else "target_weight_rebalance",
                )
                trades.append(
                    trade_payload(
                        instrument=instruments[symbol],
                        day=day,
                        side="sell",
                        price=open_prices[symbol],
                        quantity=float(quantity),
                        gross=gross,
                        fees=fees.payload(),
                        cash_after=cash,
                        event=event,
                    )
                )
            for symbol in sorted(desired_quantities):
                current = positions[symbol]
                desired = desired_quantities[symbol]
                if desired <= current:
                    continue
                maximum = (desired - current) * open_prices[symbol]
                quantity = adapter.affordable_quantity(cash, open_prices[symbol], maximum_value=maximum)
                if quantity <= 0:
                    continue
                gross = quantity * open_prices[symbol]
                fees = adapter.fees("buy", gross)
                positions[symbol] += quantity
                last_buy[symbol] = day
                cash -= gross + fees.total
                total_fees += fees.total
                turnover += gross
                event = _portfolio_event(
                    symbol=symbol,
                    technical_event=trigger_events.get(symbol),
                    stock_signal=current_stock_signals[symbol],
                    fund_signal=fund_signal,
                    report_id=report_id,
                    reason="technical_entry_or_rebalance",
                )
                trades.append(
                    trade_payload(
                        instrument=instruments[symbol],
                        day=day,
                        side="buy",
                        price=open_prices[symbol],
                        quantity=float(quantity),
                        gross=gross,
                        fees=fees.payload(),
                        cash_after=cash,
                        event=event,
                    )
                )

        close_value = cash + sum(
            positions[symbol] * float(bars_index[symbol][day_text]["close"])
            for symbol in available_symbols
        )
        curve.append(
            {
                "date": day_text,
                "equity": round(close_value, 6),
                "cash": round(cash, 6),
                "market_value": round(close_value - cash, 6),
            }
        )
        for symbol in instruments:
            event = event_index.get(symbol, {}).get(day_text)
            if event is not None:
                pending_events[symbol] = event
        previous_report_id = report_id
        previous_fund_state = fund_state
    return summarize_ledger(
        initial_cash=initial_cash,
        curve=curve,
        trades=trades,
        total_fees=total_fees,
        turnover=turnover,
        positions=positions,
        adapter={"model_id": adapter.model_id, "board_lot": adapter.board_lot},
    )


def _portfolio_event(
    *,
    symbol: str,
    technical_event: dict[str, Any] | None,
    stock_signal: dict[str, Any] | None,
    fund_signal: dict[str, Any] | None,
    report_id: str | None,
    reason: str,
) -> dict[str, Any]:
    signal_ids = list(
        dict.fromkeys(
            str(value)
            for value in [
                (technical_event or {}).get("signal_id"),
                *((technical_event or {}).get("signal_ids") or []),
                *((row or {}).get("id") for row in (stock_signal, fund_signal)),
            ]
            if value
        )
    )
    return {
        "technical_reason": (technical_event or {}).get("technical_reason") or reason,
        "signal_id": signal_ids[0] if signal_ids else None,
        "signal_ids": signal_ids,
        "source_report_set_id": report_id or (stock_signal or {}).get("source_report_set_id"),
        "subject_code": symbol,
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


def require_as_of_date(row: dict[str, Any], source: str) -> str:
    value = row.get("as_of_date")
    if not value:
        raise ValueError(f"{source} missing required as_of_date")
    return str(value)


def select_latest_signal(rows: list[dict[str, Any]], day: str) -> dict[str, Any] | None:
    latest = max(
        (row for row in rows if str(row["effective_from"]) <= day),
        key=lambda row: (
            require_as_of_date(row, "signal/report"),
            int(row.get("revision") or 0),
            str(row["effective_from"]),
        ),
        default=None,
    )
    if latest is None:
        return None
    if latest.get("expires_after") and day > str(latest["expires_after"]):
        return {**latest, "state": "BLOCKED", "expired": True}
    return latest


def select_latest_report(rows: list[dict[str, Any]], day: str) -> dict[str, Any] | None:
    return max(
        (row for row in rows if str(row["effective_date"]) <= day),
        key=lambda row: (
            require_as_of_date(row, "signal/report"),
            int(row.get("revision") or 0),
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
