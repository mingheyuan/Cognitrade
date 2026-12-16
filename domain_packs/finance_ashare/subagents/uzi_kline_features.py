"""Technical rule inputs derived from observed UZI snapshot bars."""

from __future__ import annotations

import math
import re
import statistics
from collections.abc import Mapping
from datetime import date
from itertools import pairwise
from typing import NamedTuple

from research_system.common.numbers import parse_percentage_points
from research_system.common.records import parse_values
from research_system.common.timeutil import parse_digit_date


class _Bar(NamedTuple):
    day: date | None
    close: float
    high: float
    volume: float | None


def read_quote_metric(row: Mapping[str, object], keys: tuple[str, ...]) -> float | None:
    """Use the first quoted alias, keeping UZI's percentage-point units."""
    for key in keys:
        number = parse_percentage_points(row.get(key))
        if number is not None:
            return number
    return None


def _parse_bar(raw: Mapping[str, object]) -> _Bar | None:
    close = read_quote_metric(raw, ("close", "收盘", "Close"))
    high = read_quote_metric(raw, ("high", "最高", "High"))
    low = read_quote_metric(raw, ("low", "最低", "Low"))
    # The source requires both extremes even though these rules only use the high.
    if close is None or close <= 0 or high is None or low is None:
        return None
    return _Bar(
        parse_digit_date(raw.get("date") or raw.get("日期") or raw.get("Date")),
        close,
        high,
        read_quote_metric(raw, ("volume", "成交量", "Volume")),
    )


def _parse_bars(facts: dict[str, object]) -> list[_Bar]:
    history = facts.get("history") or facts.get("market_hist") or facts
    rows = parse_values(history.get("bars")) if isinstance(history, dict) else []
    bars = [bar for row in rows if isinstance(row, dict) and (bar := _parse_bar(row)) is not None]
    # Stable sorting keeps the source order for duplicate and undated bars.
    bars.sort(key=lambda bar: bar.day or date.min)
    return bars


def _limit_threshold(symbol: str, name: str) -> float:
    code = re.sub(r"\D", "", symbol)[-6:]
    if code.startswith(("4", "8")):
        return 29.5
    if code.startswith(("300", "301", "688", "689")):
        return 19.5
    return 4.8 if name.upper().startswith(("ST", "*ST")) else 9.5


class _TechnicalRules:
    def __init__(self, bars: list[_Bar]) -> None:
        self.bars = bars
        self.closes = [bar.close for bar in bars]
        self.features: dict[str, float | bool] = {}
        self.derivations: list[str] = []

    def moving_averages(self) -> None:
        closes = self.closes
        if len(closes) >= 120:
            ma5, ma10, ma20, ma60, ma120 = (sum(closes[-n:]) / n for n in (5, 10, 20, 60, 120))
            self.features["ma_bull_aligned"] = ma5 > ma10 > ma20 > ma60 > ma120
            self.derivations.append("ma_bull_aligned=MA5>MA10>MA20>MA60>MA120")
        if len(closes) < 200:
            return
        ma200 = sum(closes[-200:]) / 200
        above = closes[-1] > ma200
        self.features["price_above_ma200"] = above
        self.derivations.append("price_above_ma200=latest_close>MA200")
        # Weinstein stage requires a comparable 200-day average from 60 sessions ago.
        if len(closes) >= 260:
            rising = ma200 > sum(closes[-260:-60]) / 200
            self.features["stage_num"] = 2 if above and rising else 1 if rising else 3 if above else 4
            self.derivations.append("stage_num=Weinstein(latest_close,MA200,MA200_60_sessions_ago)")

    def relative_strength(self) -> None:
        if len(self.closes) < 15:
            return
        changes = [current - previous for previous, current in pairwise(self.closes[-15:])]
        gain = sum(max(change, 0.0) for change in changes) / 14
        loss = sum(max(-change, 0.0) for change in changes) / 14
        if loss == 0:
            rsi = 100.0 if gain > 0 else 50.0
        else:
            rsi = 100 - 100 / (1 + gain / loss)
        self.features["rsi"] = round(rsi, 4)
        self.features["rsi_overbought"] = rsi > 70
        self.derivations.append("rsi=14_session_simple_RSI")

    def distance_from_highs(self) -> None:
        last = self.closes[-1]
        if len(self.bars) >= 60:
            high = max(bar.high for bar in self.bars[-60:])
            if high > 0:
                self.features["pct_from_60d_high"] = round((last - high) / high * 100, 4)
                self.derivations.append("pct_from_60d_high=(latest_close/max_high_60-1)*100")
        if len(self.bars) >= 200:
            window = min(250, len(self.bars))
            high = max(bar.high for bar in self.bars[-window:])
            if high > 0:
                self.features["pct_from_year_high"] = round((last - high) / high * 100, 4)
                self.derivations.append(f"pct_from_year_high=(latest_close/max_high_{window}-1)*100")

    def annual_risk(self) -> None:
        if len(self.closes) < 20:
            return
        returns = [current / previous - 1 for previous, current in pairwise(self.closes[-253:])]
        self.features["volatility_1y"] = round(statistics.stdev(returns) * math.sqrt(252) * 100, 4)
        self.derivations.append("volatility_1y=stdev(daily_returns)*sqrt(252)*100")
        window = self.closes[-252:]
        peak = window[0]
        max_drawdown = 0.0
        for close in window:
            peak = max(peak, close)
            max_drawdown = min(max_drawdown, (close - peak) / peak)
        self.features["max_drawdown_1y"] = round(max_drawdown * 100, 4)
        self.derivations.append("max_drawdown_1y=min(close/running_peak-1)*100")

    def year_to_date(self) -> None:
        dated = [(bar.day.year, bar.close) for bar in self.bars if bar.day is not None]
        if not dated:
            return
        latest_year = dated[-1][0]
        closes = [close for year, close in dated if year == latest_year]
        if len(closes) >= 2 and closes[0] > 0:
            self.features["ytd_return"] = round((closes[-1] / closes[0] - 1) * 100, 4)
            self.derivations.append("ytd_return=(latest_close/first_trading_close_of_year-1)*100")

    def volume_trend(self) -> None:
        # A missing or negative volume anywhere disqualifies the entire series.
        volumes = [bar.volume for bar in self.bars if bar.volume is not None and bar.volume >= 0]
        if len(volumes) == len(self.bars) and len(volumes) >= 20:
            average_20 = sum(volumes[-20:]) / 20
            if average_20 > 0:
                self.features["vol_amplified"] = sum(volumes[-5:]) / 5 > average_20
                self.derivations.append("vol_amplified=average_volume_5>average_volume_20")

    def recent_limit(self, symbol: str, name: str) -> None:
        if len(self.closes) < 2:
            return
        threshold = _limit_threshold(symbol, name)
        self.features["has_limit_up_recent"] = any(
            previous > 0 and (current / previous - 1) * 100 >= threshold
            for previous, current in pairwise(self.closes[-31:])
        )
        self.derivations.append(f"has_limit_up_recent=30_session_return>={threshold}%")


def derive_kline_features(
    facts: dict[str, object], *, symbol: str, name: str
) -> tuple[dict[str, float | bool], dict[str, str], list[str]]:
    """Keep the same order for values, provenance and displayed derivations."""
    bars = _parse_bars(facts)
    if not bars:
        return {}, {}, []
    rules = _TechnicalRules(bars)
    rules.moving_averages()
    rules.relative_strength()
    rules.distance_from_highs()
    rules.annual_risk()
    rules.year_to_date()
    rules.volume_trend()
    rules.recent_limit(symbol, name)
    sources = dict.fromkeys(rules.features, "kline_snapshot.history.bars")
    return rules.features, sources, rules.derivations
