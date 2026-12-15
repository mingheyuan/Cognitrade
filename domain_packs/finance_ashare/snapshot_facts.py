"""Native field projections shared by direct skill calls and historical snapshots."""

from __future__ import annotations

import math
from collections.abc import Mapping, Sequence
from copy import deepcopy
from typing import Any

from research_system.common.numbers import parse_finite_float_with_flags
from research_system.contracts.dimensions import SNAPSHOT_TYPES

UZI_FETCHER_BY_SNAPSHOT_TYPE = {
    snapshot: dimension for dimension, snapshot in SNAPSHOT_TYPES.items()
}


def missing_dimension_value(value: object) -> bool:
    """Return whether a provider value carries no usable observation.

    Zero is deliberately not treated as missing here: a verified zero can be
    a valid percentage, balance or event count.  Callers that require a
    positive metric (for example price or PE) apply that rule separately.
    """

    if value is None:
        return True
    if isinstance(value, float) and not math.isfinite(value):
        return True
    if isinstance(value, str):
        normalized = value.strip().lower()
        return normalized in {
            "",
            "-",
            "--",
            "—",
            "n/a",
            "na",
            "none",
            "null",
            "nan",
            "暂无",
            "暂无数据",
            "无数据",
        }
    if isinstance(value, (list, tuple, set, frozenset, dict)):
        return not value
    return False


def declared_ohlcv_adjustment(history: Mapping[str, object]) -> str | None:
    """Only an explicit raw request proves raw prices; absence proves nothing."""
    adjustment = history.get("adjust")
    if adjustment is None:
        return None
    return "none" if adjustment == "" else str(adjustment)


def project_native_aliases(
    snapshot_type: str, data: Mapping[str, object]
) -> dict[str, object]:
    """Expose native names for observations already present, without refetching."""
    projected = dict(data)
    if snapshot_type == "market" and missing_dimension_value(
        projected.get("market_cap")
    ):
        market_cap = parse_finite_float_with_flags(projected.get("market_cap_raw"))
        if market_cap is not None:
            # Native basic uses 亿 for display and retains full CNY precision
            # separately in market_cap_raw. Never alias raw yuan as plain 亿.
            projected["market_cap"] = f"{market_cap / 1e8:.2f}亿"
    if snapshot_type == "kline" and missing_dimension_value(
        projected.get("kline_daily")
    ):
        bars = projected.get("ohlcv")
        if isinstance(bars, list) and bars:
            projected["kline_daily"] = deepcopy(bars)
    return projected


def parse_historical_facts(
    snapshot_type: str, facts: Mapping[str, Any]
) -> dict[str, object]:
    """Project provider facts into UZI's public per-dimension data shape."""

    preferred = facts.get("_uzi_raw_result")
    if (
        isinstance(preferred, dict)
        and isinstance(preferred.get("_source"), dict)
        and (
            preferred["_source"].get("source_id") in {"tushare", "tushare_proxy"}
            or (
                snapshot_type == "valuation"
                and preferred.get("_valuation_source_policy")
            )
        )
    ):
        return project_native_aliases(snapshot_type, dict(preferred.get("data") or {}))

    if snapshot_type == "market":
        return parse_market_facts(facts)
    if snapshot_type == "fundamental":
        return parse_financial_facts(facts)
    if snapshot_type == "kline":
        return parse_kline_facts(facts)
    if snapshot_type == "valuation":
        return parse_valuation_facts(facts)
    return {
        key: value
        for key, value in facts.items()
        if not str(key).startswith("_") and key != "availability"
    }


def parse_market_facts(facts: Mapping[str, Any]) -> dict[str, object]:
    overview = dict(facts.get("market_overview") or {})
    history = dict(facts.get("market_hist") or {})
    latest = dict(history.get("latest_bar") or {})
    return project_native_aliases(
        "market",
        {
            **{
                key: overview[key]
                for key in (
                    "full_name",
                    "actual_controller",
                    "chairman",
                    "legal_rep",
                    "reg_asset",
                    "office",
                    "website",
                    "province",
                    "city",
                    "employees",
                    "main_business",
                    "business_scope",
                    "turnover_rate",
                    "amplitude",
                    "volume",
                    "turnover",
                    "free_shares",
                    "dividend_yield_ttm",
                    "name_en",
                    "staff_num",
                    "intro",
                    "office_address",
                    "float_shares",
                    "bps",
                    "high_52w",
                    "low_52w",
                    "ytd_return_pct",
                    "volume_unit",
                    "legal_rep",
                    "registered_capital_cny",
                )
                if overview.get(key) is not None
            },
            "code": facts.get("symbol") or overview.get("symbol"),
            "name": overview.get("security_name") or latest.get("name"),
            "price": overview.get("latest_price") or latest.get("close"),
            "change_pct": overview.get("pct_change") or latest.get("pct_change"),
            "industry": overview.get("industry"),
            "market_cap_raw": overview.get("market_cap"),
            "circulating_cap_raw": overview.get("float_market_cap"),
            "pe_ttm": overview.get("pe_ttm"),
            "pe_dynamic": overview.get("pe_dynamic"),
            "pb": overview.get("pb"),
            "total_shares": overview.get("total_shares"),
            "eps": overview.get("eps"),
            "listed_date": overview.get("listed_date"),
            "open": latest.get("open"),
            "high": latest.get("high"),
            "low": latest.get("low"),
            "prev_close": latest.get("pre_close"),
        },
    )


def parse_kline_facts(facts: Mapping[str, Any]) -> dict[str, object]:
    from research_system.adapters.vendors.uzi_kline_projection import native_kline_data

    history = dict(facts.get("history") or facts.get("market_hist") or {})
    bars = [
        dict(row) for row in list(history.get("bars") or []) if isinstance(row, dict)
    ]
    return project_native_aliases(
        "kline",
        {
            **calculate_kline_indicators(bars),
            **native_kline_data(bars),
            "ohlcv": bars,
            "ohlcv_adjustment": declared_ohlcv_adjustment(history),
        },
    )


def parse_valuation_facts(facts: Mapping[str, Any]) -> dict[str, object]:
    valuation = dict(facts.get("valuation") or {})
    history = list(
        valuation.get("history")
        or valuation.get("valuation_history")
        or facts.get("valuation_history")
        or []
    )
    pe = valuation.get("pe") or valuation.get("pe_ttm") or valuation.get("PE(TTM)")
    pb = valuation.get("pb") or valuation.get("市净率")
    return {
        **valuation,
        "pe": pe,
        "pb": pb,
        "pe_history": history,
        "history": history,
        "pe_quantile": _historical_percentile(history, pe, "pe_ttm"),
        "pb_quantile": _historical_percentile(history, pb, "pb"),
    }


def parse_financial_facts(facts: Mapping[str, Any]) -> dict[str, object]:
    history = [
        dict(row)
        for row in list(facts.get("financial_abstract_history") or [])
        if isinstance(row, dict)
    ]
    years: list[str] = []
    revenue: list[float] = []
    profit: list[float] = []
    roe: list[float] = []
    aliases = {
        "year": ("报告期", "报告日期", "report_date", "period", "年份"),
        "revenue": ("营业总收入", "营业收入", "revenue"),
        "profit": ("归母净利润", "净利润", "net_profit"),
        "roe": ("净资产收益率", "加权净资产收益率", "roe"),
    }

    def first(row: Mapping[str, Any], keys: tuple[str, ...]) -> Any:
        return next(
            (row.get(key) for key in keys if row.get(key) not in (None, "")), None
        )

    for row in history:
        period = first(row, aliases["year"])
        if period is None:
            continue
        years.append(str(period)[:10])
        # The historical THS endpoint returns display strings such as
        # ``123.85亿``/``2991.87万``/``9.97%``.  UZI's fetch_financials contract,
        # however, exposes the two monetary histories in 亿 and ROE as plain
        # floats; its score_dimensions implementation performs arithmetic on
        # those lists without coercion.  Normalize at the PIT projection
        # boundary while retaining the untouched provider rows in ``facts``.
        revenue.append(
            _parse_financial_number(
                first(row, aliases["revenue"]),
                monetary_yi=True,
            )
        )
        profit.append(
            _parse_financial_number(
                first(row, aliases["profit"]),
                monetary_yi=True,
            )
        )
        roe.append(_parse_financial_number(first(row, aliases["roe"])))
    return {
        "financial_years": years,
        "revenue_history": revenue,
        "net_profit_history": profit,
        "roe_history": roe,
        "financial_health": facts.get("financial_health") or {},
        "raw": facts.get("financial_abstract") or {},
        **dict(facts.get("financial_data") or {}),
    }


def _parse_financial_number(
    value: Any,
    *,
    monetary_yi: bool = False,
) -> float:
    """Project a provider display value into UZI's numeric history contract."""

    if value in (None, "", "--", "—", "-") or isinstance(value, bool):
        return 0.0
    text = str(value).strip().replace(",", "").replace("%", "")
    multiplier = 1.0
    if monetary_yi:
        if "万亿" in text or "兆" in text:
            multiplier = 10_000.0
            text = text.replace("万亿", "").replace("兆", "")
        elif "亿" in text:
            text = text.replace("亿", "")
        elif "万" in text:
            multiplier = 0.0001
            text = text.replace("万", "")
        elif "元" in text:
            multiplier = 1e-8
            text = text.replace("元", "")
    # The pinned financial score requires numeric slots even for missing display values.
    number = parse_finite_float_with_flags(text)
    if number is None:
        return 0.0
    parsed = number * multiplier
    return parsed if math.isfinite(parsed) else 0.0


def calculate_kline_indicators(bars: Sequence[Mapping[str, Any]]) -> dict[str, object]:
    closes = [
        value
        for row in bars
        if (value := parse_finite_float_with_flags(row.get("close") or row.get("收盘")))
        is not None
    ]
    if not closes:
        return {"stage": None, "ma_align": None, "macd": None}

    def average(size: int, *, offset: int = 0) -> float | None:
        end = len(closes) - offset
        start = end - size
        if start < 0 or end <= 0:
            return None
        return sum(closes[start:end]) / size

    ma20, ma60, ma200 = average(20), average(60), average(200)
    ma200_previous = average(200, offset=60)
    latest = closes[-1]
    stage = _market_stage(latest, ma200, ma200_previous)
    alignment = _moving_average_alignment(ma20, ma60, ma200)

    def ema(values: list[float], period: int) -> list[float]:
        multiplier = 2 / (period + 1)
        output = [values[0]]
        for value in values[1:]:
            output.append(value * multiplier + output[-1] * (1 - multiplier))
        return output

    ema12, ema26 = ema(closes, 12), ema(closes, 26)
    dif = [left - right for left, right in zip(ema12, ema26, strict=True)]
    signal = ema(dif, 9)
    return {
        "stage": stage,
        "ma_align": alignment,
        "ma20": ma20,
        "ma60": ma60,
        "ma200": ma200,
        "macd": {
            "dif": dif[-1],
            "dea": signal[-1],
            "histogram": (dif[-1] - signal[-1]) * 2,
        },
    }


def _market_stage(latest: float, ma200: float | None, previous: float | None) -> str:
    if ma200 is None or previous is None:
        return "insufficient_history"
    if latest > ma200 > previous:
        return "Stage 2"
    if latest < ma200 < previous:
        return "Stage 4"
    return "Stage 1" if ma200 >= previous else "Stage 3"


def _moving_average_alignment(
    ma20: float | None, ma60: float | None, ma200: float | None
) -> str:
    if ma20 is None or ma60 is None or ma200 is None:
        return "insufficient_history"
    if ma20 > ma60 > ma200:
        return "bullish"
    return "bearish" if ma20 < ma60 < ma200 else "mixed"


def _historical_percentile(
    rows: Sequence[object], current: Any, field: str
) -> float | None:
    current_value = parse_finite_float_with_flags(current)
    if current_value is None:
        return None
    values = [
        parsed
        for row in rows
        if isinstance(row, dict)
        and (parsed := parse_finite_float_with_flags(row.get(field))) is not None
        and parsed > 0
    ]
    if not values:
        return None
    return round(100 * sum(value <= current_value for value in values) / len(values), 2)
