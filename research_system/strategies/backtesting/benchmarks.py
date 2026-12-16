from __future__ import annotations

from collections.abc import Mapping, Sequence
from datetime import date
from typing import cast

from research_system.strategies.backtesting.instruments import InstrumentResolver
from research_system.strategies.backtesting.market_data_gateway import (
    MarketBar,
    MarketDataGateway,
)
from research_system.strategies.contracts import BacktestMode
from research_system.strategies.errors import StrategyDomainError


def parse_benchmark_config(
    mode: BacktestMode, payload: Mapping[str, object] | None
) -> dict[str, bool | str]:
    defaults: dict[str, bool] = {
        "fund_buy_and_hold": mode == BacktestMode.FUND_ONLY,
        "initial_disclosed_weights_static": mode in {BacktestMode.HOLDINGS_PORTFOLIO, BacktestMode.SINGLE_STOCK},
        "category_index": mode == BacktestMode.FUND_ONLY,
        "hs300": mode == BacktestMode.HOLDINGS_PORTFOLIO,
    }
    supplied = dict(payload or {})
    allowed = {*defaults, "custom_code", "custom_name"}
    unknown = set(supplied) - allowed
    if unknown:
        raise StrategyDomainError(
            "invalid_benchmark_config",
            f"包含不支持的基准字段：{', '.join(sorted(unknown))}",
        )
    for key in defaults:
        if key in supplied and not isinstance(supplied[key], bool):
            raise StrategyDomainError("invalid_benchmark_config", f"基准字段 {key} 必须是布尔值")
    custom_code = str(supplied.get("custom_code") or "").strip()
    if custom_code:
        InstrumentResolver.resolve_index(custom_code, str(supplied.get("custom_name") or custom_code))
    return {
        **defaults,
        **{key: cast(bool, supplied[key]) for key in defaults if key in supplied},
        **({"custom_code": custom_code} if custom_code else {}),
        **(
            {"custom_name": str(supplied.get("custom_name") or custom_code).strip()}
            if custom_code
            else {}
        ),
    }


def category_benchmark(payload: Mapping[str, object]) -> tuple[str | None, str]:
    name = str(
        payload.get("benchmark_name")
        or payload.get("tracking_index_name")
        or payload.get("underlying_index_name")
        or payload.get("benchmark")
        or "类别指数"
    ).strip()
    for key in ("benchmark_code", "tracking_index_code", "underlying_index_code", "index_code"):
        raw = str(payload.get(key) or "").strip().lower()
        normalized = raw.removeprefix("sh").removeprefix("sz").split(".", 1)[0]
        if len(normalized) == 6 and normalized.isdigit():
            return normalized, name or normalized
    joined = " ".join(
        str(value or "") for value in payload.values() if isinstance(value, (str, int, float))
    )
    for marker, code in (
        ("沪深300", "000300"),
        ("中证500", "000905"),
        ("中证1000", "000852"),
        ("上证50", "000016"),
        ("创业板", "399006"),
    ):
        if marker in joined:
            return code, marker
    return None, name or "类别指数"


def buy_hold_benchmark(bars: Sequence[MarketBar], start: date, end: date) -> dict[str, object]:
    rows = [row for row in bars if start.isoformat() <= str(row["date"]) <= end.isoformat()]
    if len(rows) < 2:
        return {"status": "unavailable"}
    initial_value = float(cast(str | float, rows[0]["open"]))
    curve = [
        {
            "date": str(row["date"]),
            "value": round(float(cast(str | float, row["close"])) / initial_value * 100, 6),
            "return_pct": round((float(cast(str | float, row["close"])) / initial_value - 1) * 100, 6),
        }
        for row in rows
    ]
    return {
        "status": "available",
        "start": rows[0]["date"],
        "end": rows[-1]["date"],
        "return_pct": round((float(cast(str | float, rows[-1]["close"])) / initial_value - 1) * 100, 6),
        "equity_curve": curve,
    }


def static_holdings_benchmark(
    report_schedule: Sequence[Mapping[str, object]],
    bars_by_symbol: Mapping[str, Sequence[MarketBar]],
    start: date,
    end: date,
) -> dict[str, object]:
    if not report_schedule:
        return {"status": "unavailable"}
    weights = cast(Mapping[str, float], report_schedule[0]["target_weights"])
    weighted_return = 0.0
    invested_weight = 0.0
    for symbol, weight in weights.items():
        rows = [
            row
            for row in bars_by_symbol.get(symbol, [])
            if start.isoformat() <= str(row["date"]) <= end.isoformat()
        ]
        if len(rows) < 2:
            continue
        if rows[0].get("open") is None:
            continue
        weighted_return += float(weight) * (
            float(cast(str | float, rows[-1]["close"])) / float(cast(str | float, rows[0]["open"])) - 1
        )
        invested_weight += float(weight)
    return {
        "status": "available" if invested_weight else "unavailable",
        "return_pct": round(weighted_return * 100, 6),
        "invested_weight": round(invested_weight, 6),
        "cash_weight": round(max(0.0, 1.0 - invested_weight), 6),
    }


def index_benchmark(
    gateway: MarketDataGateway,
    *,
    code: str,
    name: str,
    start_date: date,
    end_date: date,
    market_hashes: dict[str, str],
) -> dict[str, object]:
    instrument = InstrumentResolver.resolve_index(code, name)
    try:
        series = gateway.get_series(
            instrument,
            start_date=start_date,
            end_date=end_date,
            as_of_date=end_date,
        )
    except StrategyDomainError as exc:
        return {
            "status": "unavailable",
            "symbol": instrument.code,
            "name": instrument.name,
            "reason": exc.code,
        }
    market_hashes[instrument.instrument_id] = series.content_hash
    return {
        **buy_hold_benchmark(list(series.bars), start_date, end_date),
        "symbol": instrument.code,
        "name": instrument.name,
        "content_hash": series.content_hash,
    }
