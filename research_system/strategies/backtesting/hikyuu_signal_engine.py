from __future__ import annotations

from collections.abc import Sequence
from importlib import import_module, metadata
from types import ModuleType
from typing import Literal, NotRequired, Protocol, TypedDict, cast

from research_system.common.hikyuu import prepare_hikyuu_home


class SignalBar(TypedDict):
    date: str
    open: float | str
    high: float | str
    low: float | str
    close: float | str
    amount: NotRequired[float | str | None]
    volume: NotRequired[float | str | None]


class ReportSignal(TypedDict, total=False):
    id: str
    state: str | None
    effective_from: str | None
    revision: int | str | None
    expires_after: str | None
    source_report_set_id: str | None


class _Gate(TypedDict):
    state: str
    signal_id: str | None
    expired: NotRequired[bool]
    source_report_set_id: NotRequired[str | None]


class _EventMetadata(_Gate):
    technical_reason: str


class SignalEvent(_EventMetadata):
    date: str
    side: Literal["buy", "sell"]


class SignalResult(TypedDict):
    engine: dict[str, str]
    signal_model: str
    symbol: str
    asset_type: str
    events: list[SignalEvent]


class _Timestamp(Protocol):
    year: int
    month: int
    day: int


class _Record(Protocol):
    datetime: _Timestamp


class _Signal(Protocol):
    to: Sequence[_Record]

    def _add_buy_signal(self, when: _Timestamp, /) -> None: ...
    def _add_sell_signal(self, when: _Timestamp, /) -> None: ...
    def should_buy(self, when: _Timestamp, /) -> bool: ...
    def should_sell(self, when: _Timestamp, /) -> bool: ...
    def set_param(self, name: str, value: bool, /) -> None: ...


def _build_kdata(
    hku: ModuleType, symbol: str, name: str, asset_type: str, bars: list[SignalBar]
) -> Sequence[_Record]:
    if not bars:
        raise RuntimeError("report gate signal calculation requires bars")
    market = (
        "SH"
        if symbol.startswith(("5", "6", "9"))
        else ("BJ" if symbol.startswith(("4", "8", "92")) else "SZ")
    )
    stock = hku.Stock(market, symbol, name)
    stock.valid = True
    stock.type = {
        "stock": hku.constant.STOCKTYPE_A,
        "exchange_fund": hku.constant.STOCKTYPE_ETF,
        "otc_fund": hku.constant.STOCKTYPE_FUND,
    }.get(asset_type, hku.constant.STOCKTYPE_TMP)
    stock.tick = 0.0001 if asset_type == "otc_fund" else 0.01
    stock.tick_value = stock.tick
    stock.atom = 1
    stock.min_trade_number = 1 if asset_type == "otc_fund" else 100
    stock.max_trade_number = 100_000_000
    records = [
        hku.KRecord(
            hku.Datetime(bar["date"]),
            float(bar["open"]),
            float(bar["high"]),
            float(bar["low"]),
            float(bar["close"]),
            float(bar.get("amount") or 0),
            float(bar.get("volume") or 0),
        )
        for bar in bars
    ]
    stock.set_krecord_list(records, hku.Query.DAY)
    return cast(Sequence[_Record], stock.get_kdata(hku.Query(0)))


def _parse_report_gates(bars: list[SignalBar], signals: list[ReportSignal]) -> dict[str, _Gate]:
    signal_rows = sorted(
        signals,
        key=lambda row: (
            str(row.get("effective_from") or ""),
            int(row.get("revision") or 0),
        ),
    )
    gate_by_date: dict[str, _Gate] = {}
    for bar in bars:
        day = str(bar["date"])
        latest = None
        for row in signal_rows:
            if str(row.get("effective_from") or "9999-12-31") <= day:
                latest = row
            else:
                break
        if latest is None:
            gate_by_date[day] = {"state": "BLOCKED", "signal_id": None, "expired": True}
            continue
        expired = bool(latest.get("expires_after") and day > str(latest["expires_after"]))
        gate_by_date[day] = {
            "state": "BLOCKED" if expired else str(latest.get("state") or "BLOCKED"),
            "signal_id": latest.get("id"),
            "source_report_set_id": latest.get("source_report_set_id"),
            "expired": expired,
        }

    return gate_by_date


def _technical_events(
    hku: ModuleType,
    kdata: Sequence[_Record],
    bars: list[SignalBar],
    gate_by_date: dict[str, _Gate],
    fast_period: int,
    slow_period: int,
) -> list[SignalEvent]:
    metadata_by_event: dict[tuple[str, str], _EventMetadata] = {}

    def calculate(self: _Signal, _input_kdata: object) -> None:
        current = self.to
        close = hku.CLOSE(current)
        fast = hku.MA(close, fast_period)
        slow = hku.MA(close, slow_period)
        # Third-party indicators may omit the number of warm-up bars.
        start = max(
            int(getattr(fast, "discard", 0)),
            int(getattr(slow, "discard", 0)),
            1,
        )
        previous_gate = "BLOCKED"
        for index in range(start, len(current)):
            day = (
                f"{current[index].datetime.year:04d}-{current[index].datetime.month:02d}-"
                f"{current[index].datetime.day:02d}"
            )
            gate: _Gate = gate_by_date.get(day, {"state": "BLOCKED", "signal_id": None})
            state = gate["state"]
            crossed_up = fast[index] > slow[index] and fast[index - 1] <= slow[index - 1]
            crossed_down = fast[index] < slow[index] and fast[index - 1] >= slow[index - 1]
            if crossed_up and state == "ALLOW_BUY":
                self._add_buy_signal(current[index].datetime)
                metadata_by_event[(day, "buy")] = {
                    **gate,
                    "technical_reason": f"ma{fast_period}_cross_above_ma{slow_period}",
                }
            entered_avoid = state == "AVOID" and previous_gate != "AVOID"
            if crossed_down or entered_avoid:
                self._add_sell_signal(current[index].datetime)
                metadata_by_event[(day, "sell")] = {
                    **gate,
                    "technical_reason": (
                        "report_gate_avoid"
                        if entered_avoid
                        else f"ma{fast_period}_cross_below_ma{slow_period}"
                    ),
                }
            previous_gate = state

    signal: _Signal = hku.crtSG(calculate, name="CognitradeReportGateMA")
    signal.set_param("alternate", False)
    signal.to = kdata
    events: list[SignalEvent] = []
    for index, bar in enumerate(bars):
        current = kdata[index].datetime
        day = str(bar["date"])
        if signal.should_buy(current):
            events.append({"date": day, "side": "buy", **metadata_by_event[(day, "buy")]})
        if signal.should_sell(current):
            events.append({"date": day, "side": "sell", **metadata_by_event[(day, "sell")]})
    return events


def report_gate_signal_events(
    *,
    symbol: str,
    name: str,
    asset_type: str,
    bars: list[SignalBar],
    signals: list[ReportSignal],
    fast_period: int,
    slow_period: int,
) -> SignalResult:
    """Generate frozen MA events gated by point-in-time report signals."""

    hku = import_module("hikyuu")
    kdata = _build_kdata(hku, symbol, name, asset_type, bars)
    gates = _parse_report_gates(bars, signals)
    events = _technical_events(hku, kdata, bars, gates, fast_period, slow_period)
    return {
        "engine": {"name": "hikyuu", "version": metadata.version("hikyuu")},
        "signal_model": "crtSG-report-gate-ma-v1",
        "symbol": symbol,
        "asset_type": asset_type,
        "events": events,
    }


__all__ = [
    "ReportSignal",
    "SignalBar",
    "SignalEvent",
    "SignalResult",
    "prepare_hikyuu_home",
    "report_gate_signal_events",
]
