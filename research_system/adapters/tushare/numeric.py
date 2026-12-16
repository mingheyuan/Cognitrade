"""Fill evidenced native numeric fields without replacing prior observations.

All I/O goes through the caller's endpoint-specific, deadline-bound ``q``.
Private provenance is consumed by the dimension router before publication.
Current company metadata never enters a historical snapshot.
"""

from __future__ import annotations

import math
from copy import deepcopy
from datetime import date, datetime, timedelta
from typing import Protocol, cast
from zoneinfo import ZoneInfo

from research_system.adapters.tushare.queries import (
    Rows,
    RowSource,
    query_rows,
    record_query_failure,
)
from research_system.common.numbers import (
    to_float,
    to_nonnegative_float,
    to_positive_float,
)
from research_system.common.timeutil import parse_calendar_iso, parse_calendar_key
from research_system.contracts.providers import ProviderError


def has_observation(value: object) -> bool:
    match value:
        case None:
            return False
        case str():
            return value.strip() not in {"", "—", "-", "N/A", "n/a", "null", "NaN"}
        case dict() | list() | tuple():
            return bool(value)
        case float():
            return math.isfinite(value)
        case _:
            return True


def read_optional_rows(q: RowSource, api: str, **params: object) -> Rows:
    # An optional enrichment failure must never discard an acquired payload.
    try:
        records = query_rows(q, api, optional=True, **params)
    except ProviderError as exc:
        record_query_failure(exc)
        return []
    return records


def put_observation(
    data: dict[str, object],
    field: str,
    value: object,
    *,
    api: str,
    inputs: list[str],
    method: str | None = None,
) -> None:
    if not has_observation(value) or has_observation(data.get(field)):
        return
    data[field] = value
    provenance = cast(dict[str, dict[str, object]], data.setdefault("_field_provenance", {}))
    provenance[field] = {
        "origin": "derived" if method else "direct",
        "source_interface": api,
        "source_fields": inputs,
        **({"method": method} if method else {}),
    }


Row = dict[str, object]
Provenance = dict[str, Row]
_SHANGHAI = ZoneInfo("Asia/Shanghai")


def select_financial_rows(rows: Rows, target: date) -> Rows:
    cutoff = target.strftime("%Y%m%d")
    visible: list[tuple[str, str, Row]] = []
    for row in rows:
        period = parse_calendar_key(row.get("end_date"))
        published = max(parse_calendar_key(row.get("ann_date")), parse_calendar_key(row.get("f_ann_date")))
        report_type = str(row.get("report_type") or "").removesuffix(".0")
        if period and period <= cutoff and published and published <= cutoff and report_type in {"", "1", "4"}:
            visible.append((period, published, row))
    visible.sort(key=lambda item: (item[0], item[1]), reverse=True)
    return [row for _, _, row in visible]


def is_chairman_role(title: object) -> bool:
    title = str(title or "").replace(" ", "")
    return "董事长" in title and not any(
        term in title for term in ("副董事长", "董事长助理", "名誉董事长", "荣誉董事长", "离任", "前任")
    )


class MarketQueries(RowSource, Protocol):
    target: date


def enrich_basic(q: MarketQueries, code: str, historical: bool, data: dict[str, object]) -> dict[str, object]:
    result = deepcopy(data)
    # Read the current-only endpoint before optional company/history requests
    # exhaust this source's deadline. Historical requests never call rt_k.
    realtime = (
        []
        if historical
        else read_optional_rows(
            q, "rt_k", ts_code=code, fields="ts_code,name,pre_close,high,open,low,close,vol,amount,trade_time"
        )
    )
    _add_daily_observations(q, code, result)
    if not historical:
        _add_company_profile(q, code, result)
    result.pop("_tushare_stock_basic", None)
    _enrich_basic_history(q, code, result)
    if not has_observation(result.get("chairman")):
        _add_visible_chairman(q, code, result)
    if not historical:
        _apply_realtime_quote(result, realtime, code, q.target)
    return result


def _add_visible_chairman(q: MarketQueries, code: str, result: Row) -> None:
    cutoff = q.target.strftime("%Y%m%d")
    managers = read_optional_rows(
        q,
        "stk_managers",
        ts_code=code,
        end_date=cutoff,
        fields="ts_code,ann_date,name,title,begin_date,end_date",
        paginate=True,
    )
    candidates = []
    for row in managers:
        announced, begin, end = (parse_calendar_key(row.get(key)) for key in ("ann_date", "begin_date", "end_date"))
        if (
            str(row.get("ts_code") or code) == code
            and row.get("name")
            and is_chairman_role(row.get("title"))
            and announced
            and announced <= cutoff
            and begin
            and begin <= cutoff
            and (not end or end >= cutoff)
        ):
            candidates.append(row)
    names = {str(row["name"]).strip() for row in candidates}
    if len(names) == 1:
        put_observation(
            result,
            "chairman",
            names.pop(),
            api="stk_managers",
            inputs=["name", "title", "ann_date", "begin_date", "end_date"],
            method="unique_visible_chairman_with_active_term",
        )


def _add_daily_observations(q: MarketQueries, code: str, result: Row) -> None:
    cutoff = q.target.strftime("%Y%m%d")
    latest = result.pop("_tushare_daily_basic", None)
    if not isinstance(latest, dict):
        quotes = read_optional_rows(
            q,
            "daily_basic",
            ts_code=code,
            start_date=(q.target - timedelta(days=15)).strftime("%Y%m%d"),
            end_date=q.target.strftime("%Y%m%d"),
        )
        dated = [(day, r) for r in quotes if (day := parse_calendar_key(r.get("trade_date"))) and day <= cutoff]
        if not dated:
            return
        selected_day, latest = max(dated, key=lambda item: item[0])
    else:
        selected_day = parse_calendar_key(latest.get("trade_date"))
        if not selected_day or selected_day > cutoff:
            return
    observed_day = parse_calendar_key(result.get("observed_at"))
    if observed_day and selected_day != observed_day:
        return
    _add_share_metrics(result, latest)
    bars = read_optional_rows(q, "daily", ts_code=code, trade_date=selected_day)
    bar = next((r for r in bars if parse_calendar_key(r.get("trade_date")) == selected_day), None)
    if bar is not None:
        _add_daily_bar(result, bar)


def _add_share_metrics(result: Row, latest: Row) -> None:
    for source, field, scale in (
        ("total_share", "total_shares", 10000),
        ("float_share", "float_shares", 10000),
        ("free_share", "free_shares", 10000),
        ("turnover_rate", "turnover_rate", 1),
        ("dv_ttm", "dividend_yield_ttm", 1),
        ("pe", "pe_static", 1),
    ):
        value = to_float(latest.get(source))
        if value is not None:
            put_observation(
                result,
                field,
                value * scale,
                api="daily_basic",
                inputs=[source, "trade_date"],
                method="wan_shares_to_shares" if scale == 10000 else None,
            )
    for source, field in (("total_mv", "market_cap"), ("circ_mv", "circulating_cap")):
        value = to_float(latest.get(source))
        if value is not None:
            put_observation(
                result,
                field,
                f"{round(value / 10000, 1)}亿",
                api="daily_basic",
                inputs=[source, "trade_date"],
                method="wan_cny_to_display_yi",
            )
            put_observation(
                result,
                "market_cap_raw" if source == "total_mv" else "circulating_cap_raw",
                value * 10000,
                api="daily_basic",
                inputs=[source, "trade_date"],
                method="wan_cny_to_cny",
            )


def _add_daily_bar(result: Row, bar: Row) -> None:
    for source, field, scale in (
        ("open", "open", 1),
        ("high", "high", 1),
        ("low", "low", 1),
        ("pre_close", "prev_close", 1),
        ("pct_chg", "change_pct", 1),
        ("vol", "volume", 1),
        ("amount", "turnover", 1000),
    ):
        value = to_float(bar.get(source))
        if value is not None:
            put_observation(
                result,
                field,
                value * scale,
                api="daily",
                inputs=[source, "trade_date"],
                method="thousand_cny_to_cny" if scale == 1000 else None,
            )
            if source == "vol" and result.get("volume") == value:
                # Native push2 f47 and host daily bars both use hands.
                result.setdefault("volume_unit", "hands")
    high, low, prior = (to_float(bar.get(k)) for k in ("high", "low", "pre_close"))
    if high is not None and low is not None and prior is not None and prior > 0 and high >= low:
        put_observation(
            result,
            "amplitude",
            (high - low) / prior * 100,
            api="daily",
            inputs=["high", "low", "pre_close"],
            method="intraday_range_percent",
        )


def _add_company_profile(q: MarketQueries, code: str, result: dict[str, object]) -> None:
    stock = result.pop("_tushare_stock_basic", None)
    if not isinstance(stock, dict):
        stocks = read_optional_rows(q, "stock_basic", ts_code=code, fields="ts_code,enname")
        stock = next((r for r in stocks if str(r.get("ts_code") or code) == code), {})
    put_observation(result, "name_en", stock.get("enname"), api="stock_basic", inputs=["enname"])
    profiles = read_optional_rows(
        q,
        "stock_company",
        ts_code=code,
        fields="ts_code,com_name,chairman,reg_capital,introduction,employees,main_business,business_scope,website,office,province",
    )
    profile = next((r for r in profiles if str(r.get("ts_code") or code) == code), {})
    for source, field in (
        ("com_name", "full_name"),
        ("introduction", "intro"),
        ("employees", "staff_num"),
        ("main_business", "main_business"),
        ("business_scope", "business_scope"),
        ("website", "website"),
        ("office", "office_address"),
        ("province", "province"),
        ("chairman", "legal_rep"),
    ):
        value = to_float(profile.get(source)) if source == "employees" else profile.get(source)
        put_observation(result, field, value, api="stock_company", inputs=[source])
    capital = to_nonnegative_float(profile.get("reg_capital"))
    if capital is not None:
        put_observation(
            result,
            "registered_capital_cny",
            capital * 10000,
            api="stock_company",
            inputs=["reg_capital"],
            method="wan_cny_to_cny",
        )


def _parse_observation_time(raw: object) -> datetime | None:
    stamp = str(raw or "").strip().replace("Z", "+00:00")
    try:
        instant = datetime.fromisoformat(stamp)
        observed = instant.replace(tzinfo=_SHANGHAI) if instant.tzinfo is None else instant.astimezone(_SHANGHAI)
    except ValueError:
        # An undated quote cannot replace an identified observation.
        observed = None
    return observed


def _apply_realtime_quote(result: Row, rows: Rows, code: str, target: date) -> None:
    """Replace dated daily quote fields only with an identified newer quote."""
    candidates: list[tuple[datetime, Row, float]] = []
    for row in rows:
        if str(row.get("ts_code")) != code:
            continue
        close = to_positive_float(row.get("close"))
        if close is None:
            continue
        observed = _parse_observation_time(row.get("trade_time"))
        if observed is None or observed.date() > target or observed > datetime.now(_SHANGHAI):
            continue
        if parse_calendar_key(result.get("observed_at")) > observed.strftime("%Y%m%d"):
            continue
        candidates.append((observed, row, close))
    if not candidates:
        return
    observed, row, close = max(candidates, key=lambda item: item[0])
    quote = _realtime_fields(row, close)
    # Avoid attaching stale session OHLC/volume to a newer price. Valuation
    # observations keep their own valuation_date; no realtime PE is invented.
    session_fields = (
        "price",
        "latest_price",
        "open",
        "high",
        "low",
        "prev_close",
        "volume",
        "turnover",
        "amount",
        "change_pct",
        "pct_change",
        "amplitude",
    )
    sources = cast(Provenance, result.get("_field_provenance", {}))
    for field in session_fields:
        result.pop(field, None)
        sources.pop(field, None)
    provenance = cast(Provenance, quote.pop("_field_provenance"))
    result.update(quote)
    result.setdefault("_field_provenance", sources)
    sources.update(provenance)
    result["observed_at"] = observed.isoformat()
    result["quote_source_interface"] = "rt_k"
    if "volume" in quote:
        result["volume_unit"] = "hands"


def _realtime_fields(row: Row, close: float) -> Row:
    quote: Row = {}
    for source, fields, scale in (
        ("close", ("price", "latest_price"), 1),
        ("open", ("open",), 1),
        ("high", ("high",), 1),
        ("low", ("low",), 1),
        ("pre_close", ("prev_close",), 1),
        ("vol", ("volume",), 0.01),
        ("amount", ("turnover", "amount"), 1),
    ):
        value = close if source == "close" else to_nonnegative_float(row.get(source))
        if value is None:
            continue
        for field in fields:
            put_observation(
                quote,
                field,
                value * scale,
                api="rt_k",
                inputs=[source, "trade_time"],
                method="shares_to_hands" if scale == 0.01 else None,
            )
    prior = to_float(row.get("pre_close"))
    high, low = to_float(row.get("high")), to_float(row.get("low"))
    if prior is not None and prior > 0:
        for field in ("change_pct", "pct_change"):
            put_observation(
                quote,
                field,
                (close / prior - 1) * 100,
                api="rt_k",
                inputs=["close", "pre_close"],
                method="price_change_percent",
            )
        if high is not None and low is not None and high >= low >= 0:
            put_observation(
                quote,
                "amplitude",
                (high - low) / prior * 100,
                api="rt_k",
                inputs=["high", "low", "pre_close"],
                method="intraday_range_percent",
            )
    return quote


def _enrich_basic_history(q: MarketQueries, code: str, result: Row) -> None:
    indicators = result.pop("_tushare_indicator_rows", None)
    if not isinstance(indicators, list):
        indicators = read_optional_rows(
            q,
            "fina_indicator",
            ts_code=code,
            start_date=f"{q.target.year - 2}0101",
            end_date=q.target.strftime("%Y%m%d"),
            fields="ts_code,ann_date,end_date,bps,eps",
            limit=100,
        )
    indicators = select_financial_rows(indicators, q.target)
    if indicators:
        for source in ("bps", "eps"):
            put_observation(
                result,
                source,
                to_float(indicators[0].get(source)),
                api="fina_indicator",
                inputs=[source, "end_date", "ann_date"],
            )
    if all(has_observation(result.get(field)) for field in ("high_52w", "low_52w", "ytd_return_pct")):
        return
    observed = parse_calendar_iso(result.get("observed_at"))
    end = date.fromisoformat(observed) if observed else q.target
    if end > q.target:
        return
    _adjusted_price_history(q, code, result, end)


def _adjusted_price_history(q: MarketQueries, code: str, result: Row, end: date) -> None:
    year_start = date(end.year, 1, 1)
    week_start = end - timedelta(weeks=52)
    start = min(week_start, year_start - timedelta(days=15))
    quotes = read_optional_rows(
        q, "daily", ts_code=code, start_date=start.strftime("%Y%m%d"), end_date=end.strftime("%Y%m%d"), limit=1000
    )
    quotes = sorted(
        (
            r
            for r in quotes
            if start.strftime("%Y%m%d") <= parse_calendar_key(r.get("trade_date")) <= end.strftime("%Y%m%d")
        ),
        key=lambda r: parse_calendar_key(r["trade_date"]),
    )
    if not quotes:
        return
    factor_rows = read_optional_rows(
        q,
        "adj_factor",
        ts_code=code,
        start_date=start.strftime("%Y%m%d"),
        end_date=end.strftime("%Y%m%d"),
        limit=1000,
    )
    factors = {
        parse_calendar_key(r.get("trade_date")): to_float(r.get("adj_factor"))
        for r in factor_rows
        if parse_calendar_key(r.get("trade_date")) <= end.strftime("%Y%m%d")
    }
    anchor = factors.get(parse_calendar_key(quotes[-1]["trade_date"]))
    if anchor is None or anchor <= 0:
        return  # raw-price jumps across splits are not investment returns
    window = [r for r in quotes if parse_calendar_key(r["trade_date"]) >= week_start.strftime("%Y%m%d")]

    def adjusted(row: Row, field: str) -> float | None:
        value, factor = to_float(row.get(field)), factors.get(parse_calendar_key(row["trade_date"]))
        return value * factor / anchor if value is not None and factor is not None and factor > 0 else None

    if window:
        for source, field, reducer in (("high", "high_52w", max), ("low", "low_52w", min)):
            values = [adjusted(row, source) for row in window]
            if None not in values:
                put_observation(
                    result,
                    field,
                    reducer(cast(list[float], values)),
                    api="daily+adj_factor",
                    inputs=[f"daily.{source}", "adj_factor.adj_factor", "trade_date"],
                    method="observed_52_calendar_week_extreme_adjusted_to_latest_visible_factor",
                )
    baseline = [r for r in quotes if parse_calendar_key(r["trade_date"]) < year_start.strftime("%Y%m%d")]
    if baseline and parse_calendar_key(quotes[-1]["trade_date"]) >= year_start.strftime("%Y%m%d"):
        prior, latest = adjusted(baseline[-1], "close"), adjusted(quotes[-1], "close")
        if prior is not None and prior > 0 and latest is not None:
            put_observation(
                result,
                "ytd_return_pct",
                (latest / prior - 1) * 100,
                api="daily+adj_factor",
                inputs=["daily.close", "adj_factor.adj_factor", "trade_date"],
                method="adjusted_price_return_since_last_observed_close_before_calendar_year",
            )
    sources = cast(Provenance | None, result.get("_field_provenance"))
    if sources and any(field in sources for field in ("high_52w", "low_52w", "ytd_return_pct")):
        result["price_history_basis"] = {
            "adjustment": "factor-adjusted to latest visible close, not current-day factor",
            "window_start": week_start.isoformat(),
            "window_end": end.isoformat(),
            "observed_bars": len(window),
            "complete_calendar_coverage_claimed": False,
        }


def financial_extra_projection(rows: dict[str, Rows], native: dict[str, object]) -> dict[str, object]:
    """Pure same-period native accounting additions; inputs already PIT-filtered."""
    annual = next(
        (r for r in rows.get("indicator", []) if parse_calendar_key(r.get("end_date")).endswith("1231")), {}
    )
    years_reported = cast(list[str], native.get("financial_years", []))
    periods = [str(y) + "1231" for y in years_reported]
    by_period = {parse_calendar_key(r.get("end_date")): r for r in rows.get("indicator", [])}
    for field, source in (
        ("gross_margin_history", "grossprofit_margin"),
        ("net_margin_history", "netprofit_margin"),
    ):
        values = [to_float(by_period.get(period, {}).get(source)) for period in periods]
        if any(v is not None for v in values):
            put_observation(
                native,
                field,
                values,
                api="fina_indicator",
                inputs=[source, "end_date"],
                method="annual_series_aligned_to_financial_years",
            )
    margin, turnover, debt = (
        to_float(annual.get(k)) for k in ("netprofit_margin", "assets_turn", "debt_to_assets")
    )
    multiplier = 100 / (100 - debt) if debt is not None and debt != 0 and debt < 100 else None
    if margin is not None and turnover is not None and multiplier is not None:
        dupont = {
            "net_margin_pct": round(margin, 2),
            "asset_turnover": round(turnover, 3),
            "equity_multiplier": round(multiplier, 2),
            "roe_reconstructed_pct": round(margin * turnover * multiplier, 2),
            "roe_quality": "leverage_driven"
            if multiplier >= 2.5 and margin < 10
            else "margin_driven"
            if margin >= 15
            else "balanced",
        }
        put_observation(
            native,
            "dupont",
            dupont,
            api="fina_indicator",
            inputs=["netprofit_margin", "assets_turn", "debt_to_assets", "end_date"],
            method="native_annual_dupont_and_quality_heuristic",
        )
    _add_dividend_history(rows.get("dividends", []), native)
    return native


def _add_dividend_history(dividends: Rows, native: Row) -> None:
    by_year: dict[str, float] = {}
    for row in dividends:
        amount = to_float(row.get("cash_div_tax"))
        # Native UZI groups cash distributions by announcement year, not the
        # financial year to which the dividend is attributed.
        announced = parse_calendar_key(row.get("ann_date")) or parse_calendar_key(row.get("imp_ann_date"))
        if amount is not None and amount > 0 and announced:
            by_year[announced[:4]] = by_year.get(announced[:4], 0) + amount * 10
    if by_year:
        years = sorted(by_year)[-5:]
        put_observation(
            native,
            "dividend_years",
            years,
            api="dividend",
            inputs=["end_date", "ann_date", "imp_ann_date", "ex_date"],
            method="implemented_dividend_years",
        )
        put_observation(
            native,
            "dividend_amounts",
            [round(by_year[y], 2) for y in years],
            api="dividend",
            inputs=["cash_div_tax", "ann_date", "imp_ann_date"],
            method="implemented_pretax_cash_per_share_to_per10_announcement_year_sum",
        )
        put_observation(
            native,
            "dividend_yields",
            [round(by_year[y] / 20, 2) for y in years],
            api="dividend",
            inputs=["cash_div_tax", "ann_date", "imp_ann_date"],
            method="native_UZI_cash_per10_divided_by_fixed_20_hypothesis_not_measured_yield",
        )
        provenance = cast(dict[str, dict[str, object]], native.get("_field_provenance", {}))
        if "dividend_yields" in provenance:
            provenance["dividend_yields"]["hypothesis"] = True
        native["dividend_basis"] = "implemented pretax cash per 10 shares, grouped by native announcement year"
        native["dividend_yields_basis"] = {
            "method": "native UZI dividend_amounts / 20",
            "hypothesis": True,
            "measured_yield": False,
            "limitation": "fixed denominator; not based on observed prices and must not be interpreted as a measured dividend yield",
        }


def visible_dividends(rows: Rows, target: date) -> Rows:
    cutoff = target.strftime("%Y%m%d")
    unique: dict[tuple[str, str, str], dict[str, object]] = {}
    for row in rows:
        period = parse_calendar_key(row.get("end_date"))
        announced = max(parse_calendar_key(row.get("ann_date")), parse_calendar_key(row.get("imp_ann_date")))
        ex_date = parse_calendar_key(row.get("ex_date"))
        if (
            not period
            or period > cutoff
            or not announced
            or announced > cutoff
            or not ex_date
            or ex_date > cutoff
            or str(row.get("div_proc") or "") != "实施"
        ):
            continue
        key = (str(row.get("ts_code") or ""), period, ex_date)
        if key not in unique or announced > max(
            parse_calendar_key(unique[key].get("ann_date")), parse_calendar_key(unique[key].get("imp_ann_date"))
        ):
            unique[key] = row
    return list(unique.values())
