"""Fill evidenced native numeric fields without replacing prior observations.

All I/O goes through the caller's endpoint-specific, deadline-bound ``q``.
Private provenance is consumed by the dimension router before publication.
Current company metadata never enters a historical snapshot.
"""
from __future__ import annotations

import ast
import math
from copy import deepcopy
from datetime import date, timedelta
from functools import lru_cache
from pathlib import Path
from typing import Protocol, cast

from research_system.adapters.tushare.queries import (
    Rows,
    RowSource,
    query_rows,
    record_query_failure,
)
from research_system.common.numbers import to_float
from research_system.common.timeutil import parse_calendar_iso, parse_calendar_key
from research_system.contracts.providers import ProviderError


def _present(value: object) -> bool:
    if value is None:
        return False
    if isinstance(value, str):
        return value.strip() not in {"", "—", "-", "N/A", "n/a", "null", "NaN"}
    if isinstance(value, (dict, list, tuple)):
        return bool(value)
    return not isinstance(value, float) or math.isfinite(value)


def _rows(q: RowSource, api: str, **params: object) -> Rows:
    # An optional enrichment failure must never discard an acquired payload.
    try:
        records = query_rows(q, api, optional=True, **params)
    except ProviderError as exc:
        record_query_failure(exc)
        return []
    return records


def _put(
    data: dict[str, object], field: str, value: object, *, api: str,
    inputs: list[str], method: str | None = None,
) -> None:
    if not _present(value) or _present(data.get(field)):
        return
    data[field] = value
    provenance = cast(dict[str, dict[str, object]], data.setdefault("_field_provenance", {}))
    provenance[field] = {
        "origin": "derived" if method else "direct",
        "source_interface": api,
        "source_fields": inputs,
        **({"method": method} if method else {}),
    }


def _visible_financial(rows, target):
    cutoff = target.strftime("%Y%m%d")
    visible = []
    for row in rows:
        period = parse_calendar_key(row.get("end_date"))
        published = max(parse_calendar_key(row.get("ann_date")), parse_calendar_key(row.get("f_ann_date")))
        report_type = str(row.get("report_type") or "").removesuffix(".0")
        if period and period <= cutoff and published and published <= cutoff and report_type in {"", "1", "4"}:
            visible.append(row)
    return sorted(visible, key=lambda r: (parse_calendar_key(r.get("end_date")), max(parse_calendar_key(r.get("ann_date")), parse_calendar_key(r.get("f_ann_date")))), reverse=True)


class MarketQueries(RowSource, Protocol):
    target: date


def enrich_basic(
    q: MarketQueries, code: str, historical: bool, data: dict[str, object]
) -> dict[str, object]:
    result = deepcopy(data)
    # Read the current-only endpoint before optional company/history requests
    # exhaust this source's deadline. Historical requests never call rt_k.
    realtime = [] if historical else _rows(q, "rt_k", ts_code=code,
        fields="ts_code,name,pre_close,high,open,low,close,vol,amount,trade_time")
    _add_daily_observations(q, code, result)
    if not historical:
        _add_company_profile(q, code, result)
    result.pop("_tushare_stock_basic", None)
    _enrich_basic_history(q, code, result)
    if not _present(result.get("chairman")):
        cutoff = q.target.strftime("%Y%m%d")
        managers = _rows(q, "stk_managers", ts_code=code, end_date=cutoff,
                         fields="ts_code,ann_date,name,title,begin_date,end_date", paginate=True)
        candidates = []
        for row in managers:
            announced, begin, end = (parse_calendar_key(row.get(key)) for key in ("ann_date", "begin_date", "end_date"))
            if (str(row.get("ts_code") or code) == code and row.get("name") and _chairman_role(row.get("title"))
                    and announced and announced <= cutoff and begin and begin <= cutoff
                    and (not end or end >= cutoff)):
                candidates.append(row)
        names = {str(row["name"]).strip() for row in candidates}
        if len(names) == 1:
            _put(result, "chairman", names.pop(), api="stk_managers", inputs=["name", "title", "ann_date", "begin_date", "end_date"], method="unique_visible_chairman_with_active_term")
    if not historical:
        _apply_realtime_quote(result, realtime, code, q.target)
    return result


def _add_daily_observations(
    q: MarketQueries, code: str, result: dict[str, object]
) -> None:
    latest = result.pop("_tushare_daily_basic", None)
    if not isinstance(latest, dict):
        quotes = _rows(q, "daily_basic", ts_code=code,
                       start_date=(q.target - timedelta(days=15)).strftime("%Y%m%d"),
                       end_date=q.target.strftime("%Y%m%d"))
        quotes = [r for r in quotes if parse_calendar_key(r.get("trade_date")) and parse_calendar_key(r["trade_date"]) <= q.target.strftime("%Y%m%d")]
        latest = max(quotes, key=lambda r: parse_calendar_key(r["trade_date"])) if quotes else {}
    selected_day = parse_calendar_key(latest.get("trade_date"))
    observed_day = parse_calendar_key(result.get("observed_at"))
    if selected_day and selected_day <= q.target.strftime("%Y%m%d") and (not observed_day or selected_day == observed_day):
        for source, field, scale in (
            ("total_share", "total_shares", 10000),
            ("float_share", "float_shares", 10000), ("free_share", "free_shares", 10000),
            ("turnover_rate", "turnover_rate", 1), ("dv_ttm", "dividend_yield_ttm", 1),
            ("pe", "pe_static", 1),
        ):
            value = to_float(latest.get(source))
            if value is not None:
                _put(result, field, value * scale, api="daily_basic", inputs=[source, "trade_date"],
                     method="wan_shares_to_shares" if scale == 10000 else None)
        for source, field in (("total_mv", "market_cap"), ("circ_mv", "circulating_cap")):
            value = to_float(latest.get(source))
            if value is not None:
                _put(result, field, f"{round(value / 10000, 1)}亿", api="daily_basic", inputs=[source, "trade_date"], method="wan_cny_to_display_yi")
                _put(result, "market_cap_raw" if source == "total_mv" else "circulating_cap_raw", value * 10000,
                     api="daily_basic", inputs=[source, "trade_date"], method="wan_cny_to_cny")

        bars = _rows(q, "daily", ts_code=code, trade_date=selected_day)
        bar = next((r for r in bars if parse_calendar_key(r.get("trade_date")) == selected_day), {})
        for source, field, scale in (
            ("open", "open", 1), ("high", "high", 1), ("low", "low", 1),
            ("pre_close", "prev_close", 1), ("pct_chg", "change_pct", 1),
            ("vol", "volume", 1), ("amount", "turnover", 1000),
        ):
            value = to_float(bar.get(source))
            if value is not None:
                _put(result, field, value * scale, api="daily", inputs=[source, "trade_date"],
                     method="thousand_cny_to_cny" if scale == 1000 else None)
                if source == "vol" and result.get("volume") == value:
                    # Native push2 f47 and host daily bars both use hands.
                    result.setdefault("volume_unit", "hands")
        high, low, prior = (to_float(bar.get(k)) for k in ("high", "low", "pre_close"))
        if high is not None and low is not None and prior is not None and prior > 0 and high >= low:
            _put(result, "amplitude", (high - low) / prior * 100, api="daily", inputs=["high", "low", "pre_close"], method="intraday_range_percent")


def _add_company_profile(
    q: MarketQueries, code: str, result: dict[str, object]
) -> None:
    stock = result.pop("_tushare_stock_basic", None)
    if not isinstance(stock, dict):
        stocks = _rows(q, "stock_basic", ts_code=code, fields="ts_code,enname")
        stock = next((r for r in stocks if str(r.get("ts_code") or code) == code), {})
    _put(result, "name_en", stock.get("enname"), api="stock_basic", inputs=["enname"])
    profiles = _rows(q, "stock_company", ts_code=code,
                     fields="ts_code,com_name,chairman,reg_capital,introduction,employees,main_business,business_scope,website,office,province")
    profile = next((r for r in profiles if str(r.get("ts_code") or code) == code), {})
    for source, field in (("com_name", "full_name"), ("introduction", "intro"),
                          ("employees", "staff_num"), ("main_business", "main_business"),
                          ("business_scope", "business_scope"), ("website", "website"),
                          ("office", "office_address"), ("province", "province"), ("chairman", "legal_rep")):
        value = to_float(profile.get(source)) if source == "employees" else profile.get(source)
        _put(result, field, value, api="stock_company", inputs=[source])
    capital = to_float(profile.get("reg_capital"))
    if capital is not None and capital >= 0:
        _put(result, "registered_capital_cny", capital * 10000, api="stock_company", inputs=["reg_capital"], method="wan_cny_to_cny")


def _apply_realtime_quote(result, rows, code, target):
    """Replace dated daily quote fields only with an identified newer quote."""
    from datetime import datetime
    from zoneinfo import ZoneInfo
    shanghai = ZoneInfo("Asia/Shanghai")
    candidates = []
    for row in rows:
        if str(row.get("ts_code")) != code or (to_float(row.get("close")) or 0) <= 0:
            continue
        stamp = str(row.get("trade_time") or "").strip()
        try:
            observed = datetime.fromisoformat(stamp.replace("Z", "+00:00"))
            observed = observed.replace(tzinfo=shanghai) if observed.tzinfo is None else observed.astimezone(shanghai)
        except ValueError:
            continue  # no timestamp: do not label an undated price realtime
        if observed.date() > target or observed > datetime.now(shanghai):
            continue
        if parse_calendar_key(result.get("observed_at")) > observed.strftime("%Y%m%d"):
            continue
        candidates.append((observed, row))
    if not candidates:
        return
    observed, row = max(candidates, key=lambda item: item[0])
    quote = {}
    for source, fields, scale in (
        ("close", ("price", "latest_price"), 1), ("open", ("open",), 1),
        ("high", ("high",), 1), ("low", ("low",), 1),
        ("pre_close", ("prev_close",), 1), ("vol", ("volume",), .01),
        ("amount", ("turnover", "amount"), 1),
    ):
        value = to_float(row.get(source))
        if value is None or value < 0:
            continue
        for field in fields:
            _put(quote, field, value * scale, api="rt_k", inputs=[source, "trade_time"],
                 method="shares_to_hands" if scale == .01 else None)
    close, prior = to_float(row.get("close")), to_float(row.get("pre_close"))
    high, low = to_float(row.get("high")), to_float(row.get("low"))
    if prior is not None and prior > 0:
        for field in ("change_pct", "pct_change"):
            _put(quote, field, (close / prior - 1) * 100, api="rt_k", inputs=["close", "pre_close"], method="price_change_percent")
        if high is not None and low is not None and high >= low >= 0:
            _put(quote, "amplitude", (high - low) / prior * 100, api="rt_k", inputs=["high", "low", "pre_close"], method="intraday_range_percent")
    # Avoid attaching stale session OHLC/volume to a newer price. Valuation
    # observations keep their own valuation_date; no realtime PE is invented.
    session_fields = ("price", "latest_price", "open", "high", "low", "prev_close", "volume", "turnover", "amount", "change_pct", "pct_change", "amplitude")
    for field in session_fields:
        result.pop(field, None)
        result.get("_field_provenance", {}).pop(field, None)
    provenance = quote.pop("_field_provenance", {})
    result.update(quote)
    result.setdefault("_field_provenance", {}).update(provenance)
    result["observed_at"] = observed.isoformat()
    result["quote_source_interface"] = "rt_k"
    if "volume" in quote:
        result["volume_unit"] = "hands"


def _enrich_basic_history(q, code, result):
    indicators = result.pop("_tushare_indicator_rows", None)
    if not isinstance(indicators, list):
        indicators = _rows(q, "fina_indicator", ts_code=code, start_date=f"{q.target.year - 2}0101", end_date=q.target.strftime("%Y%m%d"),
                           fields="ts_code,ann_date,end_date,bps,eps", limit=100)
    indicators = _visible_financial(indicators, q.target)
    for source in ("bps", "eps"):
        if indicators:
            _put(result, source, to_float(indicators[0].get(source)), api="fina_indicator", inputs=[source, "end_date", "ann_date"])
    if all(_present(result.get(field)) for field in ("high_52w", "low_52w", "ytd_return_pct")):
        return
    observed = parse_calendar_iso(result.get("observed_at"))
    end = date.fromisoformat(observed) if observed else q.target
    if end > q.target:
        return
    year_start = date(end.year, 1, 1)
    week_start = end - timedelta(weeks=52)
    start = min(week_start, year_start - timedelta(days=15))
    quotes = _rows(q, "daily", ts_code=code, start_date=start.strftime("%Y%m%d"), end_date=end.strftime("%Y%m%d"), limit=1000)
    quotes = sorted((r for r in quotes if start.strftime("%Y%m%d") <= parse_calendar_key(r.get("trade_date")) <= end.strftime("%Y%m%d")), key=lambda r: parse_calendar_key(r["trade_date"]))
    if not quotes:
        return
    factors = _rows(q, "adj_factor", ts_code=code, start_date=start.strftime("%Y%m%d"), end_date=end.strftime("%Y%m%d"), limit=1000)
    factors = {parse_calendar_key(r.get("trade_date")): to_float(r.get("adj_factor")) for r in factors if parse_calendar_key(r.get("trade_date")) <= end.strftime("%Y%m%d")}
    anchor = factors.get(parse_calendar_key(quotes[-1]["trade_date"]))
    if anchor is None or anchor <= 0:
        return  # raw-price jumps across splits are not investment returns
    window = [r for r in quotes if parse_calendar_key(r["trade_date"]) >= week_start.strftime("%Y%m%d")]
    def adjusted(row, field):
        value, factor = to_float(row.get(field)), factors.get(parse_calendar_key(row["trade_date"]))
        return value * factor / anchor if value is not None and factor is not None and factor > 0 else None
    if window:
        for source, field, reducer in (("high", "high_52w", max), ("low", "low_52w", min)):
            values = [adjusted(row, source) for row in window]
            if all(v is not None for v in values):
                _put(result, field, reducer(values), api="daily+adj_factor", inputs=[f"daily.{source}", "adj_factor.adj_factor", "trade_date"], method="observed_52_calendar_week_extreme_adjusted_to_latest_visible_factor")
    baseline = [r for r in quotes if parse_calendar_key(r["trade_date"]) < year_start.strftime("%Y%m%d")]
    if baseline and parse_calendar_key(quotes[-1]["trade_date"]) >= year_start.strftime("%Y%m%d"):
        prior, latest = adjusted(baseline[-1], "close"), adjusted(quotes[-1], "close")
        if prior is not None and prior > 0 and latest is not None:
            _put(result, "ytd_return_pct", (latest / prior - 1) * 100, api="daily+adj_factor", inputs=["daily.close", "adj_factor.adj_factor", "trade_date"], method="adjusted_price_return_since_last_observed_close_before_calendar_year")
    if any(field in result.get("_field_provenance", {}) for field in ("high_52w", "low_52w", "ytd_return_pct")):
        result["price_history_basis"] = {"adjustment": "factor-adjusted to latest visible close, not current-day factor", "window_start": week_start.isoformat(), "window_end": end.isoformat(), "observed_bars": len(window), "complete_calendar_coverage_claimed": False}


@lru_cache(maxsize=1)
def _dcf_functions():
    source = Path(__file__).resolve().parents[3] / "domain_packs/finance_ashare/vendor/uzi_3_9_2/scripts/fetch_valuation.py"
    tree = ast.parse(source.read_text(encoding="utf-8"), filename=str(source))
    names = {"simple_dcf", "dcf_sensitivity_matrix"}
    selected = [n for n in tree.body if isinstance(n, ast.FunctionDef) and n.name in names]
    if {n.name for n in selected} != names:
        raise ValueError("native_dcf_functions_changed")
    namespace = {}
    exec(compile(ast.Module(body=selected, type_ignores=[]), str(source), "exec"), namespace)
    return namespace["simple_dcf"], namespace["dcf_sensitivity_matrix"]


def _compute_ttm_fcf(cashflow_rows, target):
    """Compute strict-PIT TTM free cash flow (OCF - CapEx) from cashflow rows."""
    visible = _visible_financial(cashflow_rows, target)
    by_period = {}
    for row in visible:
        period = parse_calendar_key(row.get("end_date"))
        if not period:
            continue
        ocf = to_float(row.get("n_cashflow_act"))
        capex = to_float(row.get("c_pay_acq_const_fiolta"))
        if ocf is None or capex is None:
            continue
        # Keep the latest announced row per reporting period.
        if period not in by_period:
            by_period[period] = {
                "end_date": period,
                "published_at": max(parse_calendar_key(row.get("ann_date")), parse_calendar_key(row.get("f_ann_date"))),
                "ocf": ocf,
                "capex": abs(capex),
                "fcf": ocf - abs(capex),
            }
    if not by_period:
        return None
    latest_period = max(by_period)
    latest = by_period[latest_period]
    if latest_period.endswith("1231"):
        return {
            "fcf_ttm": latest["fcf"],
            "ocf_ttm": latest["ocf"],
            "capex_ttm": latest["capex"],
            "formula": "annual_ocf_minus_capex",
            "financial_period": parse_calendar_iso(latest_period),
            "published_at": parse_calendar_iso(latest["published_at"]),
            "periods_used": [parse_calendar_iso(latest_period)],
        }
    prev_year = str(int(latest_period[:4]) - 1)
    prev_annual = by_period.get(f"{prev_year}1231")
    prev_same = by_period.get(f"{prev_year}{latest_period[4:]}")
    if prev_annual and prev_same:
        ocf_ttm = latest["ocf"] + prev_annual["ocf"] - prev_same["ocf"]
        capex_ttm = latest["capex"] + prev_annual["capex"] - prev_same["capex"]
        fcf_ttm = ocf_ttm - capex_ttm
        return {
            "fcf_ttm": fcf_ttm,
            "ocf_ttm": ocf_ttm,
            "capex_ttm": capex_ttm,
            "formula": "ttm_ytd_plus_prev_annual_minus_prev_ytd",
            "financial_period": parse_calendar_iso(latest_period),
            "published_at": parse_calendar_iso(latest["published_at"]),
            "periods_used": [parse_calendar_iso(latest_period), parse_calendar_iso(prev_annual["end_date"]), parse_calendar_iso(prev_same["end_date"])],
        }
    if prev_annual:
        return {
            "fcf_ttm": prev_annual["fcf"],
            "ocf_ttm": prev_annual["ocf"],
            "capex_ttm": prev_annual["capex"],
            "formula": "latest_annual_ocf_minus_capex",
            "financial_period": parse_calendar_iso(prev_annual["end_date"]),
            "published_at": parse_calendar_iso(prev_annual["published_at"]),
            "periods_used": [parse_calendar_iso(prev_annual["end_date"])],
        }
    return None


def enrich_valuation(q, code, data):
    result = deepcopy(data)
    cached = result.pop("_tushare_daily_basic", {})
    if _present(result.get("dcf")):
        return result
    simple_dcf, sensitivity = _dcf_functions()

    # Prefer true reported Free Cash Flow (TTM OCF - CapEx) from cashflow.
    cf_rows = _rows(
        q, "cashflow", ts_code=code,
        start_date=f"{q.target.year - 3}0101", end_date=q.target.strftime("%Y%m%d"),
        fields="ts_code,ann_date,f_ann_date,end_date,report_type,n_cashflow_act,c_pay_acq_const_fiolta",
    )
    ttm_fcf = _compute_ttm_fcf(cf_rows, q.target)

    fcf_input = None
    dcf_api = None
    dcf_inputs: list[str] = []
    dcf_method = ""
    basis: dict = {}

    if ttm_fcf and ttm_fcf["fcf_ttm"] > 0:
        fcf_input = ttm_fcf["fcf_ttm"]
        dcf_api = "cashflow"
        dcf_inputs = ["n_cashflow_act", "c_pay_acq_const_fiolta", "end_date", "ann_date", "f_ann_date"]
        dcf_method = "two_stage_dcf_on_reported_ttm_fcf"
        basis = {
            "model": "reported_fcf_ttm_two_stage_dcf",
            "cash_flow_input": "reported TTM free cash flow (n_cashflow_act - c_pay_acq_const_fiolta)",
            "formula": ttm_fcf["formula"],
            "fcf_ttm_yuan": round(ttm_fcf["fcf_ttm"], 2),
            "ocf_ttm_yuan": round(ttm_fcf["ocf_ttm"], 2),
            "capex_ttm_yuan": round(ttm_fcf["capex_ttm"], 2),
            "financial_period": ttm_fcf["financial_period"],
            "periods_used": ttm_fcf["periods_used"],
            "published_at": ttm_fcf["published_at"],
        }
    else:
        income = _visible_financial(_rows(q, "income", ts_code=code,
            start_date=f"{q.target.year - 7}0101", end_date=q.target.strftime("%Y%m%d"),
            fields="ts_code,ann_date,f_ann_date,end_date,report_type,n_income_attr_p"), q.target)
        annual = next((r for r in income if parse_calendar_key(r.get("end_date")).endswith("1231")), {})
        profit = to_float(annual.get("n_income_attr_p"))
        if profit is None or profit <= 0:
            return result
        fcf_input = profit * .8
        dcf_api = "income"
        dcf_inputs = ["n_income_attr_p", "end_date", "ann_date", "f_ann_date"]
        dcf_method = "native_simple_dcf_net_profit_times_0.8_proxy"
        basis = {
            "model": "native UZI simple_dcf",
            "cash_flow_input": "annual parent net profit × 0.8 proxy; not reported FCF",
            "financial_period": parse_calendar_iso(annual.get("end_date")),
            "published_at": parse_calendar_iso(max(parse_calendar_key(annual.get("ann_date")), parse_calendar_key(annual.get("f_ann_date")))),
            "fallback_reason": (
                "reported_ttm_fcf_non_positive" if ttm_fcf else "cashflow_unavailable"
            ),
            **({"reported_ttm_fcf_yuan": round(ttm_fcf["fcf_ttm"], 2)} if ttm_fcf else {}),
        }

    dcf = simple_dcf(fcf_latest=fcf_input)
    basis["assumptions"] = dcf["assumptions"]
    _put(result, "dcf_simple", dcf, api=dcf_api, inputs=dcf_inputs, method=dcf_method)
    _put(result, "dcf", f"¥{dcf['intrinsic_value_total'] / 1e8:.1f}亿", api=dcf_api, inputs=dcf_inputs[:2], method="reported_fcf_dcf_display" if dcf_api == "cashflow" else "native_dcf_display")
    _put(result, "dcf_basis", basis, api=dcf_api, inputs=dcf_inputs, method="dcf_model_provenance")
    shares = to_float(result.get("shares_outstanding"))
    price = to_float(result.get("price"))
    # Router's valuation history contains PE/PB, not a stock price. Never use
    # PE as price or assume native's historical 1e9-share convenience default.
    if isinstance(cached, dict) and parse_calendar_key(cached.get("trade_date")) and parse_calendar_key(cached["trade_date"]) <= q.target.strftime("%Y%m%d"):
        price = price if price is not None else to_float(cached.get("close"))
        raw_shares = to_float(cached.get("total_share"))
        shares = shares if shares is not None else raw_shares * 10000 if raw_shares is not None else None
    if shares is not None and shares > 0 and price is not None and price > 0:
        matrix = sensitivity(fcf_input, [8, 9, 10, 11, 12], [6, 8, 10, 12], price, shares_out=shares)
        _put(result, "dcf_sensitivity", matrix, api=f"{dcf_api}+daily_basic", inputs=[f"{dcf_api}.{dcf_inputs[0]}", "daily_basic.total_share", "daily_basic.close"], method="reported_fcf_dcf_sensitivity_matrix" if dcf_api == "cashflow" else "native_dcf_sensitivity_matrix")
    return result


def _chairman_role(title):
    title = str(title or "").replace(" ", "")
    return "董事长" in title and not any(term in title for term in ("副董事长", "董事长助理", "名誉董事长", "荣誉董事长", "离任", "前任"))


def enrich_governance(q, code, historical, data):
    result = deepcopy(data)
    _put(result, "insider", result.get("insider_trades_1y"), api="stk_holdertrade",
         inputs=["ann_date", "holder_name", "in_de", "change_vol"], method="native_trailing_year_holder_trade_display_alias")
    cutoff = q.target.strftime("%Y%m%d")
    # Legacy disclosed-event caches are not controller cumulative ratios.
    # The dimension router derives pledge before reaching this enrichment.
    result.pop("_tushare_pledge_rows", None)
    from .controller_pledge import sanitize_governance_pledge
    result = sanitize_governance_pledge(result)

    managers = _rows(q, "stk_managers", ts_code=code, end_date=cutoff,
                     fields="ts_code,ann_date,name,title,begin_date,end_date", paginate=True)
    terms = {}
    for raw in managers:
        if str(raw.get("ts_code") or code) != code:
            continue
        announced, begin = parse_calendar_key(raw.get("ann_date")), parse_calendar_key(raw.get("begin_date"))
        name = str(raw.get("name") or "").strip()
        if not name or not _chairman_role(raw.get("title")) or not announced or announced > cutoff or not begin or begin > cutoff:
            continue
        end = parse_calendar_key(raw.get("end_date"))
        # A future end date can be a planned term expiry; don't expose it as
        # an already observed resignation or use it to create a future change.
        term = {"name": name, "title": str(raw["title"]), "begin_date": parse_calendar_iso(begin),
                "ann_date": parse_calendar_iso(announced), "end_date": parse_calendar_iso(end) if end and end <= cutoff else None}
        key = (name, begin)
        if key not in terms or announced > parse_calendar_key(terms[key]["ann_date"]):
            terms[key] = term
    ordered = sorted(terms.values(), key=lambda r: (parse_calendar_key(r["begin_date"]), parse_calendar_key(r["ann_date"]), r["name"]))
    _put(result, "chairman_terms", ordered, api="stk_managers", inputs=["name", "title", "ann_date", "begin_date", "end_date"], method="visible_chairman_terms")
    transitions = []
    names_by_start = {}
    for term in ordered:
        names_by_start.setdefault(term["begin_date"], set()).add(term["name"])
    ambiguous_starts = sorted(day for day, names in names_by_start.items() if len(names) > 1)
    lower = (q.target - timedelta(days=365)).strftime("%Y%m%d")
    for prior, current in zip(ordered, ordered[1:]):
        start = parse_calendar_key(current["begin_date"])
        if current["name"] != prior["name"] and parse_calendar_key(prior["begin_date"]) < start and lower <= start <= cutoff:
            transitions.append({"from": prior["name"], "to": current["name"], "effective_date": current["begin_date"], "ann_date": current["ann_date"]})
    if not ambiguous_starts:
        _put(result, "chairman_turnover", transitions, api="stk_managers", inputs=["name", "title", "ann_date", "begin_date", "end_date"], method="distinct_chairman_succession_observed_in_trailing_365_days")
    if ordered:
        result["chairman_coverage"] = {"start": parse_calendar_iso(lower), "end": q.target.isoformat(), "complete_history_claimed": False,
            "ambiguous_term_starts": ambiguous_starts,
            "empty_changes_mean": "no confirmed transition in returned terms; not proof of no turnover"}
    return result


def enrich_research(q, code, data):
    result = deepcopy(data)
    records = result.pop("_tushare_report_rows", [])
    records = records if isinstance(records, list) else []
    cutoff = q.target.strftime("%Y%m%d")
    by_report = {}
    for row in records:
        report_day = parse_calendar_key(row.get("report_date"))
        if not report_day or report_day > cutoff:
            continue
        key = tuple(str(row.get(k) or "") for k in ("report_date", "org_name", "report_title", "author_name"))
        minimum, maximum = to_float(row.get("min_price")), to_float(row.get("max_price"))
        if (minimum is not None and minimum <= 0) or (maximum is not None and maximum <= 0):
            continue
        if minimum is None and maximum is None or minimum is not None and maximum is not None and minimum > maximum:
            continue
        candidate = {"date": parse_calendar_iso(report_day), "broker": row.get("org_name"), "title": row.get("report_title"),
                     "author": row.get("author_name"), "minimum": minimum, "maximum": maximum,
                     "currency": "CNY", "basis": "report_rc quoted target bounds; not EPS × PE"}
        if key not in by_report:
            by_report[key] = candidate
        elif any(by_report[key][field] != candidate[field] for field in ("minimum", "maximum")):
            # Different prediction-period rows with conflicting target bounds
            # cannot silently become multiple independent broker forecasts.
            by_report[key]["conflicting_bounds"] = True
    targets = [r for r in by_report.values() if not r.get("conflicting_bounds")]
    targets.sort(key=lambda r: (r["date"], str(r["broker"])), reverse=True)
    _put(result, "broker_target_price_ranges", targets, api="report_rc", inputs=["report_date", "org_name", "report_title", "author_name", "min_price", "max_price"], method="deduplicated_quoted_target_ranges")
    target = to_float(result.get("target_price_avg"))
    if target is not None and target > 0:
        _put(result, "target_avg", f"¥{target}", api="report_rc", inputs=["eps", "pe", "quarter"], method="native_implied_target_display")
        if not _present(result.get("upside")):
            quotes = _rows(q, "daily", ts_code=code, start_date=(q.target - timedelta(days=15)).strftime("%Y%m%d"), end_date=cutoff)
            quotes = sorted((r for r in quotes if parse_calendar_key(r.get("trade_date")) and parse_calendar_key(r["trade_date"]) <= cutoff), key=lambda r: parse_calendar_key(r["trade_date"]), reverse=True)
            price = to_float(quotes[0].get("close")) if quotes else None
            if price is not None and price > 0:
                _put(result, "upside", f"{(target / price - 1) * 100:+.1f}%", api="report_rc+daily", inputs=["report_rc.eps", "report_rc.pe", "daily.close", "daily.trade_date"], method="native_implied_target_to_latest_visible_close_return")
                result["upside_basis"] = {"price": price, "price_date": parse_calendar_iso(quotes[0]["trade_date"]), "target_basis": "native EPS × PE implied target, not a broker quoted target"}
    for recent in result.get("recent_reports", []):
        matches = [row for row in records if parse_calendar_key(row.get("report_date")) == parse_calendar_key(recent.get("date"))
                   and str(row.get("org_name") or "") == str(recent.get("broker") or "")
                   and str(row.get("report_title") or "") == str(recent.get("title") or "")
                   and (not recent.get("author") or row.get("author_name") == recent["author"])
                   and parse_calendar_key(row.get("report_date")) <= cutoff and str(row.get("quarter")) == f"{q.target.year}Q4"]
        for source in ("eps", "pe"):
            values = {to_float(row.get(source)) for row in matches if to_float(row.get(source)) is not None}
            field = f"{source}_{q.target.year}"
            if len(values) == 1 and not _present(recent.get(field)):
                recent[field] = values.pop()
                result.setdefault("_field_provenance", {})[f"recent_reports[].{field}"] = {
                    "origin": "direct", "source_interface": "report_rc", "source_fields": [source, "quarter", "report_date"]}
    _enrich_research_documents(q, code, result)
    return result


def _enrich_research_documents(q, code, result):
    """Use document URLs returned by research_report, never manufacture one."""
    from urllib.parse import urlsplit
    start = (q.target - timedelta(days=365)).strftime("%Y%m%d")
    cutoff = q.target.strftime("%Y%m%d")
    rows = _rows(q, "research_report", ts_code=code, report_type="个股研报",
                 start_date=start, end_date=cutoff, paginate=True,
                 fields="trade_date,title,abstr,author,ts_code,inst_csname,url,report_type")
    documents = []
    for row in rows:
        day = parse_calendar_key(row.get("trade_date"))
        if str(row.get("ts_code")) != code or not day or not start <= day <= cutoff:
            continue
        title, broker = str(row.get("title") or "").strip(), str(row.get("inst_csname") or "").strip()
        if not title or not broker:
            continue
        record = {"date": parse_calendar_iso(day), "title": title, "broker": broker, "author": row.get("author"),
                  "summary": row.get("abstr"), "source_interface": "research_report"}
        url = str(row.get("url") or "").strip()
        try:
            parsed = urlsplit(url)
            if parsed.scheme in {"https", "http"} and parsed.hostname and not parsed.username:
                record["pdf"] = url
        except ValueError:
            pass
        documents.append(record)
    if not documents:
        return
    documents.sort(key=lambda r: (r["date"], r["title"], r["broker"]), reverse=True)
    documents = list({(r["date"], r["title"], r["broker"]): r for r in documents}.values())
    _put(result, "research_documents", documents, api="research_report", inputs=["trade_date", "title", "inst_csname", "url", "abstr"])
    recent = result.get("recent_reports") or []
    if recent:
        for report in recent:
            matches = [d for d in documents if all(d[k] == report.get(k) for k in ("date", "title", "broker"))]
            if len(matches) == 1:
                for field in ("pdf", "summary"):
                    if not _present(report.get(field)) and _present(matches[0].get(field)):
                        report[field] = matches[0][field]
                        result.setdefault("_field_provenance", {})[f"recent_reports[].{field}"] = {
                            "origin": "direct", "source_interface": "research_report", "source_fields": ["url" if field == "pdf" else "abstr"],
                            "join": "exact_publication_date_title_broker"}
    else:
        _put(result, "recent_reports", documents[:10], api="research_report", inputs=["trade_date", "title", "inst_csname", "url", "abstr"])


def financial_extra_projection(rows: dict[str, Rows], native: dict[str, object]) -> dict[str, object]:
    """Pure same-period native accounting additions; inputs already PIT-filtered."""
    annual = next((r for r in rows.get("indicator", []) if parse_calendar_key(r.get("end_date")).endswith("1231")), {})
    years_reported = cast(list[str], native.get("financial_years", []))
    periods = [str(y) + "1231" for y in years_reported]
    by_period = {parse_calendar_key(r.get("end_date")): r for r in rows.get("indicator", [])}
    for field, source in (("gross_margin_history", "grossprofit_margin"), ("net_margin_history", "netprofit_margin")):
        values = [to_float(by_period.get(period, {}).get(source)) for period in periods]
        if any(v is not None for v in values):
            _put(native, field, values, api="fina_indicator", inputs=[source, "end_date"], method="annual_series_aligned_to_financial_years")
    margin, turnover, debt = (to_float(annual.get(k)) for k in ("netprofit_margin", "assets_turn", "debt_to_assets"))
    multiplier = 100 / (100 - debt) if debt is not None and debt != 0 and debt < 100 else None
    if margin is not None and turnover is not None and multiplier is not None:
        dupont = {"net_margin_pct": round(margin, 2), "asset_turnover": round(turnover, 3),
            "equity_multiplier": round(multiplier, 2), "roe_reconstructed_pct": round(margin * turnover * multiplier, 2),
            "roe_quality": "leverage_driven" if multiplier >= 2.5 and margin < 10 else "margin_driven" if margin >= 15 else "balanced"}
        _put(native, "dupont", dupont, api="fina_indicator", inputs=["netprofit_margin", "assets_turn", "debt_to_assets", "end_date"], method="native_annual_dupont_and_quality_heuristic")
    dividends = rows.get("dividends", [])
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
        _put(native, "dividend_years", years, api="dividend", inputs=["end_date", "ann_date", "imp_ann_date", "ex_date"], method="implemented_dividend_years")
        _put(native, "dividend_amounts", [round(by_year[y], 2) for y in years], api="dividend", inputs=["cash_div_tax", "ann_date", "imp_ann_date"], method="implemented_pretax_cash_per_share_to_per10_announcement_year_sum")
        _put(native, "dividend_yields", [round(by_year[y] / 20, 2) for y in years], api="dividend", inputs=["cash_div_tax", "ann_date", "imp_ann_date"], method="native_UZI_cash_per10_divided_by_fixed_20_hypothesis_not_measured_yield")
        provenance = cast(dict[str, dict[str, object]], native.get("_field_provenance", {}))
        if "dividend_yields" in provenance:
            provenance["dividend_yields"]["hypothesis"] = True
        native["dividend_basis"] = "implemented pretax cash per 10 shares, grouped by native announcement year"
        native["dividend_yields_basis"] = {"method": "native UZI dividend_amounts / 20", "hypothesis": True,
            "measured_yield": False, "limitation": "fixed denominator; not based on observed prices and must not be interpreted as a measured dividend yield"}
    return native


def visible_dividends(rows: Rows, target: date) -> Rows:
    cutoff = target.strftime("%Y%m%d")
    unique: dict[tuple[str, str, str], dict[str, object]] = {}
    for row in rows:
        period = parse_calendar_key(row.get("end_date"))
        announced = max(parse_calendar_key(row.get("ann_date")), parse_calendar_key(row.get("imp_ann_date")))
        ex_date = parse_calendar_key(row.get("ex_date"))
        if not period or period > cutoff or not announced or announced > cutoff or not ex_date or ex_date > cutoff or str(row.get("div_proc") or "") != "实施":
            continue
        key = (str(row.get("ts_code") or ""), period, ex_date)
        if key not in unique or announced > max(parse_calendar_key(unique[key].get("ann_date")), parse_calendar_key(unique[key].get("imp_ann_date"))):
            unique[key] = row
    return list(unique.values())


def enrich_peers(q, code, data):
    """Extend same-industry peer observations without comparing mixed years."""
    result = deepcopy(data)
    raw = result.pop("_tushare_peer_rows", [])
    cached = result.pop("_tushare_peer_financials", {})
    result.pop("_tushare_peer_members", None)
    if isinstance(raw, list):
        cutoff = q.target.strftime("%Y%m%d")
        day = parse_calendar_key(result.get("valuation_date"))
        raw = [r for r in raw if isinstance(r, dict) and parse_calendar_key(r.get("trade_date")) and parse_calendar_key(r["trade_date"]) <= cutoff
               and (not day or parse_calendar_key(r["trade_date"]) == day)]
        _put(result, "peers_top20_raw", raw[:20], api="index_member_all+daily_basic",
             inputs=["index_member_all.ts_code", "daily_basic.ts_code", "daily_basic.total_mv", "daily_basic.trade_date"],
             method="same_industry_members_sorted_by_same_day_market_cap_top20")
    table = result.get("peer_table") or []
    if not table:
        return result
    own = next((r for r in table if r.get("is_self") or str(r.get("symbol") or r.get("code")) == code), None)
    peers = [r for r in table if r is not own]
    if own is None or not peers:
        return result
    by_company = {}
    for item in table:
        ticker = str(item.get("symbol") or item.get("code") or "")
        if not ticker:
            continue
        rows = cached.get(ticker) if isinstance(cached, dict) else None
        if isinstance(rows, dict):
            rows = list(rows.values())
        if not isinstance(rows, list):
            rows = _rows(q, "fina_indicator", ts_code=ticker, start_date=f"{q.target.year - 7}0101",
                         end_date=q.target.strftime("%Y%m%d"), fields="ts_code,ann_date,end_date,roe_waa,grossprofit_margin,or_yoy", limit=500)
        annual = {}
        for row in _visible_financial(rows, q.target):
            period = parse_calendar_key(row.get("end_date"))
            if period.endswith("1231"):
                annual.setdefault(period, row)
        by_company[ticker] = annual
    own_code = str(own.get("symbol") or own.get("code"))
    own_periods = by_company.get(own_code, {})
    for source, field, label, column in (("roe_waa", "roe_vs", "ROE", "roe"),
        ("grossprofit_margin", "gross_margin_vs", "毛利率", "gross_margin"), ("or_yoy", "growth_vs", "营收同比增长", "revenue_growth")):
        for period in sorted(own_periods, reverse=True):
            self_value = to_float(own_periods[period].get(source))
            if self_value is None:
                continue
            observations = []
            for peer in peers:
                ticker = str(peer.get("symbol") or peer.get("code"))
                value = to_float(by_company.get(ticker, {}).get(period, {}).get(source))
                if value is not None:
                    observations.append((peer, value))
            if not observations:
                continue
            average = sum(value for _, value in observations) / len(observations)
            _put(result, field, f"{self_value - average:+.1f}pp", api="fina_indicator+index_member_all",
                 inputs=[source, "end_date", "ann_date", "index_member_all.ts_code"], method="same_annual_period_self_minus_observed_peer_mean_percentage_points")
            result.setdefault("peer_comparison_basis", {})[field] = {"self": self_value, "peer_mean": average,
                "sample_size": len(observations), "selected_peer_count": len(peers), "financial_period": parse_calendar_iso(period), "unit": "percentage_points"}
            for item, value in [(own, self_value), *observations]:
                # A table row has one period label: do not place a different
                # year's metric under that label when only the comparison is available.
                item_period = parse_calendar_key(item.get("financial_period") or item.get("reporting_period"))
                if (not item_period or item_period == period) and not _present(item.get(column)):
                    item[column] = value
                    item["financial_period"] = parse_calendar_iso(period)
                    result.setdefault("_field_provenance", {})[f"peer_table[].{column}"] = {
                        "origin": "direct", "source_interface": "fina_indicator", "source_fields": [source, "end_date", "ann_date"]}
            comparisons = result.setdefault("peer_comparison", [])
            if not any(row.get("name") == label for row in comparisons):
                comparisons.append({"name": label, "self": self_value, "peer": average,
                    "sample_size": len(observations), "financial_period": parse_calendar_iso(period)})
            break
    return result


@lru_cache(maxsize=1)
def _native_upstream_hints():
    source = Path(__file__).resolve().parents[3] / "domain_packs/finance_ashare/vendor/uzi_3_9_2/scripts/fetch_chain.py"
    tree = ast.parse(source.read_text(encoding="utf-8"), filename=str(source))
    assignment = next(n for n in ast.walk(tree) if isinstance(n, ast.Assign)
                      and any(isinstance(target, ast.Name) and target.id == "_UPSTREAM_HINTS" for target in n.targets))
    return ast.literal_eval(assignment.value)


def enrich_chain(q, code, historical, data):
    """Native business-text heuristics are hypotheses, never supplier evidence."""
    result = deepcopy(data)
    profile = result.pop("_tushare_company", None)
    industry = result.pop("_tushare_industry", None)
    if historical:
        # stock_company has no historical version/publication semantics.
        profile = {}
    elif not isinstance(profile, dict):
        profiles = _rows(q, "stock_company", ts_code=code, fields="ts_code,main_business,business_scope")
        profile = next((r for r in profiles if str(r.get("ts_code") or code) == code), {})
    biz, scope = str(profile.get("main_business") or "").strip(), str(profile.get("business_scope") or "").strip()
    product = str(result.get("products") or "").strip()
    if not _present(product):
        product = ""
    if biz or scope:
        _put(result, "ths_zyjs", {"主营业务": biz, "经营范围": scope[:200]}, api="stock_company",
             inputs=["main_business", "business_scope"], method="native_business_description_schema_from_tushare_not_ths_provider")
    if biz:
        _put(result, "products", biz[:100], api="stock_company", inputs=["main_business"], method="native_business_text_fallback_for_products")
        _put(result, "downstream", biz[:80], api="stock_company", inputs=["main_business"], method="native_business_text_downstream_hypothesis")
    combined = f"{biz} {product} {scope}"
    upstream = next((value for keyword, value in _native_upstream_hints().items() if keyword in combined), None)
    if upstream is None and scope:
        upstream = f"(从经营范围推断) {scope[:80]}"
    if upstream:
        _put(result, "upstream", upstream, api="stock_company+fina_mainbz", inputs=["stock_company.main_business", "stock_company.business_scope", "fina_mainbz.bz_item"], method="native_upstream_keyword_hypothesis_not_verified_supplier_relationship")
    if any(field in result.get("_field_provenance", {}) for field in ("upstream", "downstream")):
        result["chain_inference_basis"] = {"native_rule": "fetch_chain business/product/scope text heuristic", "hypothesis": True,
            "verified_customer_supplier_relationship": False}
        for field in ("upstream", "downstream"):
            if field in result.get("_field_provenance", {}):
                result["_field_provenance"][field]["hypothesis"] = True
    if historical and not upstream:
        if not _present(industry):
            members = _rows(q, "index_member_all", ts_code=code)
            members = [r for r in members if str(r.get("ts_code")) == code and parse_calendar_key(r.get("in_date"))
                       and parse_calendar_key(r["in_date"]) <= q.target.strftime("%Y%m%d")
                       and (not parse_calendar_key(r.get("out_date")) or parse_calendar_key(r["out_date"]) > q.target.strftime("%Y%m%d"))]
            if members:
                member = max(members, key=lambda row: parse_calendar_key(row["in_date"]))
                industry = member.get("l3_name") or member.get("l2_name") or member.get("l1_name")
        if _present(industry):
            hint = next((value for keyword, value in _native_upstream_hints().items() if keyword in str(industry)), None)
            if hint:
                _put(result, "industry_chain_hypothesis", {"industry": industry, "upstream_hint": hint,
                    "hypothesis": True, "verified_customer_supplier_relationship": False}, api="index_member_all",
                    inputs=["l3_name", "l2_name", "l1_name", "in_date", "out_date"], method="native_keyword_dictionary_applied_to_industry_analogy_not_native_business_field")
    return result
