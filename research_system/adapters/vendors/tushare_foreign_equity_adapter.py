"""Market-specific TuShare inputs projected to the pinned UZI data contract.

No A-share interface is used here. Optional API failures preserve independent
observations, and a report period is never substituted for publication evidence.
Official schemas: tushare.pro/document/2?doc_id=191,192,252,254,388..396.
"""
from __future__ import annotations

from datetime import date, datetime, time, timedelta
import math
import re
from time import monotonic
from typing import TYPE_CHECKING
from zoneinfo import ZoneInfo

from .market_router import MarketRouter
from .provider_execution import safe_provider_error_type
from .uzi_kline_projection import native_kline_data

from research_system.adapters.tushare.queries import QUERY_ERRORS, RowSource, Rows, record_query_failure
from research_system.common.numbers import to_float

if TYPE_CHECKING:
    from .tushare_dimension_router import DimensionQueries

_ZONES = {"HK": ZoneInfo("Asia/Hong_Kong"), "US": ZoneInfo("America/New_York")}
_SHANGHAI = ZoneInfo("Asia/Shanghai")


def classify_foreign_ticker(ticker: str) -> tuple[str, str] | None:
    """Return HK/US and the vendor code; other markets use the existing fallback."""
    symbol = str(ticker or "").strip().upper()
    if symbol.endswith(".US") and re.fullmatch(r"[A-Z][A-Z.\-]{0,5}", symbol[:-3]):
        symbol = symbol[:-3]
    route = MarketRouter().classify(symbol=symbol)
    if route.market == "hk_equity":
        match = re.search(r"\d+", symbol)
        if match and len(match[0]) <= 5:
            return "HK", f"{match[0].zfill(5)}.HK"
    if route.market == "us_equity":
        return "US", route.normalized_symbol
    return None


def parse_foreign_report_day(value: object) -> date | None:
    value = str(value or "").strip().replace("-", "")[:8]
    try:
        return datetime.strptime(value, "%Y%m%d").date()
    except ValueError:
        return None


def _present(value):
    from research_system.contracts.native_fields import native_empty_value
    return not native_empty_value(value) and (not isinstance(value, float) or math.isfinite(value))


def _record_error(q, api, kind):
    if hasattr(q, "errors"):
        detail = {"api": api, "error_type": kind}
        if detail not in q.errors:
            q.errors.append(detail)


def _rows(q: RowSource, api: str, **params: object) -> Rows:
    if getattr(q, "deadline", math.inf) <= monotonic():
        _record_error(q, api, "TimeoutError")
        return []
    try:
        rows = q.rows(api, optional=True, **params)
    except QUERY_ERRORS as exc:
        record_query_failure(exc)
        _record_error(q, api, safe_provider_error_type(exc))
        return []
    return [dict(row) for row in rows]


def _put(data, key, value, api, fields, method=None):
    if not _present(value):
        return
    data[key] = value
    data.setdefault("_field_provenance", {})[key] = {
        "origin": "derived" if method else "direct", "source_interface": api,
        "source_fields": fields, **({"method": method} if method else {}),
    }


def _cutoff(q):
    boundary = datetime.combine(q.target, time.max, _SHANGHAI)
    explicit = getattr(q, "cutoff_at", None)
    if explicit:
        try:
            point = explicit if isinstance(explicit, datetime) else datetime.fromisoformat(str(explicit).replace("Z", "+00:00"))
            if point.tzinfo is None:
                point = point.replace(tzinfo=_SHANGHAI)
            return min(point, boundary)
        except ValueError:
            # Invalid cutoffs must not silently expand visibility to end of day.
            raise ValueError("invalid_foreign_publication_cutoff") from None
    return boundary


def _published(value, market):
    day = parse_foreign_report_day(value)
    if day is None:
        return None
    raw = str(value).strip()
    if len(raw) > 10 and ("T" in raw or " " in raw):
        try:
            point = datetime.fromisoformat(raw.replace("Z", "+00:00"))
            return point if point.tzinfo else point.replace(tzinfo=_ZONES[market])
        except ValueError:
            return None
    # Date-only disclosures are conservatively visible at local end of day.
    return datetime.combine(day, time.max, _ZONES[market])


def _matches(row, code):
    return str(row.get("ts_code") or "").upper() == code


def _quotes(q, code, market, days):
    api = f"{market.lower()}_daily"
    start = q.target - timedelta(days=days)
    cutoff = _cutoff(q)
    cache_key = (api, code, cutoff.isoformat())
    cached = getattr(q, "_foreign_quote_cache", {}).get(cache_key)
    if cached and cached[0] <= start:
        return api, [row for row in cached[1] if parse_foreign_report_day(row["trade_date"]) >= start]
    rows = _rows(q, api, ts_code=code, start_date=start.strftime("%Y%m%d"), end_date=q.target.strftime("%Y%m%d"),
                 **({"fields": "ts_code,trade_date,close,open,high,low,pre_close,change,pct_change,vol,amount,vwap,turnover_ratio,total_mv,pe,pb"} if market == "US" else {}))
    visible = {}
    for row in rows:
        day = parse_foreign_report_day(row.get("trade_date"))
        # Hong Kong's final daily record is published around 18:00. US records
        # cannot exist before the New York close (including DST conversion).
        close = time(18) if market == "HK" else time(16)
        if _matches(row, code) and day and start <= day <= q.target and datetime.combine(day, close, _ZONES[market]) <= cutoff:
            visible[day] = row
    ordered = [visible[day] for day in sorted(visible)]
    if ordered:
        if not hasattr(q, "_foreign_quote_cache"):
            q._foreign_quote_cache = {}
        q._foreign_quote_cache[cache_key] = (start, ordered)
    return api, ordered


def fetch_financial_rows(q: DimensionQueries, code: str, market: str, historical: bool) -> tuple[str, Rows]:
    api = f"{market.lower()}_fina_indicator"
    cutoff = _cutoff(q)
    rows = _rows(q, api, ts_code=code, start_date=f"{q.target.year - 7}0101", end_date=q.target.strftime("%Y%m%d"))
    visible = []
    for row in rows:
        period = parse_foreign_report_day(row.get("end_date"))
        if not _matches(row, code) or not period or period > cutoff.astimezone(_ZONES[market]).date():
            continue
        publication = row.get("notice_date") if market == "US" else row.get("ann_date") or row.get("notice_date")
        point = _published(publication, market)
        if point is not None and point > cutoff:
            continue
        if point is None and (historical or market == "US"):
            _record_error(q, api, "PublicationEvidenceMissing")
            continue
        visible.append(row)
    return api, sorted(visible, key=lambda r: (parse_foreign_report_day(r["end_date"]), str(r.get("notice_date") or r.get("ann_date") or "")))


def normalize_report_currency(value: object) -> object:
    return {"美元": "USD", "港元": "HKD", "港币": "HKD", "人民币": "CNY", "人民币元": "CNY"}.get(str(value), value)


def _basic(q, code, market, historical):
    data = {}
    api = f"{market.lower()}_basic"
    basics = _rows(q, api, ts_code=code)
    basic = next((row for row in basics if _matches(row, code)), {})
    listed = parse_foreign_report_day(basic.get("list_date"))
    if listed and listed <= q.target:
        _put(data, "listed_date", listed.isoformat(), api, ["list_date"])
    if basic and not historical and (not listed or listed <= q.target):
        for source, field in (("name", "name"), ("fullname", "full_name"), ("enname", "english_name"), ("isin", "isin"), ("trade_unit", "lot_size")):
            _put(data, field, basic.get(source), api, [source])
        _put(data, "currency", normalize_report_currency(basic.get("curr_type")) if market == "HK" else "USD", api, ["curr_type"] if market == "HK" else ["market=US"])
    quote_api, rows = _quotes(q, code, market, 20)
    if rows:
        last = rows[-1]
        for source, field in (("close", "price"), ("open", "open"), ("high", "high"), ("low", "low"),
                              ("pre_close", "prev_close"), ("vol", "volume"), ("amount", "turnover"),
                              ("pct_change" if market == "US" else "pct_chg", "change_pct"), ("pe", "pe"), ("pb", "pb"), ("turnover_ratio", "turnover_rate")):
            _put(data, field, to_float(last.get(source)), quote_api, [source, "trade_date"])
        _put(data, "observed_at", datetime.combine(parse_foreign_report_day(last["trade_date"]), time(16, 10) if market == "HK" else time(16), _ZONES[market]).isoformat(), quote_api, ["trade_date"])
        data["quote_adjustment"] = "unadjusted"
        # US docs leave total_mv's unit/basis unspecified; never convert it to
        # native market_cap_raw (currency units) or invent pe_ttm from plain PE.
        _put(data, "quote_raw", last, quote_api, list(last))
        if market == "US":
            data.setdefault("currency", "USD")
            data["pe_basis"] = "reported_pe_unspecified"
        if market == "HK":
            data["volume_unit"] = "shares"
    indicator_api, indicators = fetch_financial_rows(q, code, market, historical)
    if indicators:
        latest = indicators[-1]
        _put(data, "eps", to_float(latest.get("basic_eps")), indicator_api, ["basic_eps", "end_date", "notice_date" if market == "US" else "ann_date"])
        if _present(data.get("eps")):
            data["eps_currency"] = normalize_report_currency(latest.get("currency_abbr") or latest.get("currency"))
            data["eps_period"] = parse_foreign_report_day(latest["end_date"]).isoformat()
    if data:
        data["code"] = code
        data["market"] = market
    return data


def is_annual_report(row: dict[str, object]) -> bool:
    return (str(row.get("ind_type") or "").upper() in {"Q4", "Y"}
            or str(row.get("date_type") or "") == "年报"
            or str(row.get("report_type") or "").upper() in {"Q4", "年报", "年度"}
            or str(row.get("report_type") or "").upper().endswith("/FY"))


def _financial(q, code, market, historical):
    data = {}
    api, rows = fetch_financial_rows(q, code, market, historical)
    if rows:
        _put(data, "financial_indicator_raw", rows, api, ["*"])
        latest = rows[-1]
        currency = normalize_report_currency(latest.get("currency_abbr") or latest.get("currency"))
        _put(data, "currency", currency, api, ["currency", "currency_abbr"])
        data["financial_period"] = parse_foreign_report_day(latest["end_date"]).isoformat()
        data["financial_basis"] = "annual" if is_annual_report(latest) else "reported_interim"
        data["financial_publication_basis"] = "notice_date" if market == "US" else "ann_date" if latest.get("ann_date") else "notice_date" if latest.get("notice_date") else "current_snapshot"
        published = latest.get("notice_date") or latest.get("ann_date")
        if published:
            data["financial_published_at"] = _published(published, market).isoformat()
        profit_key = "parent_holder_netprofit" if market == "US" else "holder_profit"
        # All ratio fields are vendor percentage points or multiples, not
        # yfinance's decimal ratios. Do not multiply them by 100.
        for source, field in (("roe_avg", "roe"), ("net_profit_ratio", "net_margin"),
                              ("gross_profit_ratio", "gross_margin"), ("roic_yearly", "roic")):
            number = to_float(latest.get(source))
            if number is not None:
                _put(data, field, f"{number:.1f}%", api, [source, "end_date"], "percentage_point_display")
        for source, field in (("basic_eps", "eps"), ("bps", "bps")):
            _put(data, field, to_float(latest.get(source)), api, [source, "end_date"])
        health = {}
        for source, field in (("debt_asset_ratio", "debt_ratio"), ("current_ratio", "current_ratio"), ("roic_yearly", "roic")):
            value = to_float(latest.get(source))
            if value is not None:
                health[field] = value
                data.setdefault("_field_provenance", {})[f"financial_health.{field}"] = {"origin": "direct", "source_interface": api, "source_fields": [source, "end_date"]}
        if health:
            data["financial_health"] = health
        yoy = to_float(latest.get("operate_income_yoy"))
        if yoy is not None:
            _put(data, "revenue_growth_yoy", yoy, api, ["operate_income_yoy", "end_date"])
            _put(data, "revenue_growth", f"{yoy:+.1f}%", api, ["operate_income_yoy", "end_date"], "percentage_point_display")
            data.update(revenue_growth_period=data["financial_period"], revenue_growth_basis="reported_yoy")
        profit_yoy = to_float(latest.get(profit_key + "_yoy"))
        if profit_yoy is not None:
            _put(data, "profit_growth", f"{profit_yoy:.1f}%", api, [profit_key + "_yoy", "end_date"], "percentage_point_display")
        annual_by_period = {parse_foreign_report_day(row["end_date"]): row for row in rows if is_annual_report(row)
                            and currency and normalize_report_currency(row.get("currency_abbr") or row.get("currency")) == currency}
        annual = [annual_by_period[key] for key in sorted(annual_by_period)][-6:]
        if annual:
            _put(data, "financial_years", [str(row.get("std_report_date") or row["end_date"])[:4] for row in annual], api, ["std_report_date", "end_date"])
            for source, field, divisor in (("operate_income", "revenue_history", 1e8), (profit_key, "net_profit_history", 1e8),
                                            ("roe_avg", "roe_history", 1), ("gross_profit_ratio", "gross_margin_history", 1), ("net_profit_ratio", "net_margin_history", 1)):
                values = [to_float(row.get(source)) for row in annual]
                if any(value is not None for value in values):
                    _put(data, field, [round(value / divisor, 2) if value is not None else None for value in values], api,
                         [source, "currency", "end_date"], "reporting_currency_to_100_million" if divisor == 1e8 else "annual_period_selection")
            data["financial_amount_unit"] = "100_million_reporting_currency"
    # Long-form statements have no native publication-date column. Keep their
    # real rows for current reports; period alone cannot prove historical use.
    if not historical:
        for kind in ("income", "balancesheet", "cashflow"):
            statement_api = f"{market.lower()}_{kind}"
            params = {"period": rows[-1]["end_date"]} if rows else {"start_date": f"{q.target.year - 1}0101", "end_date": q.target.strftime("%Y%m%d")}
            statement = [r for r in _rows(q, statement_api, ts_code=code, **params)
                         if _matches(r, code) and parse_foreign_report_day(r.get("end_date")) and parse_foreign_report_day(r["end_date"]) <= q.target]
            _put(data, f"{kind}_raw", statement, statement_api, ["*"])
    return data


def _kline(q, code, market):
    api, rows = _quotes(q, code, market, 800)
    bars = []
    for row in rows:
        out = {key: to_float(row.get(source)) for key, source in (("open", "open"), ("high", "high"), ("low", "low"), ("close", "close"), ("volume", "vol"))}
        if any(out[key] is None or out[key] <= 0 for key in ("open", "high", "low", "close")) or out["volume"] is None or out["volume"] < 0:
            continue
        out["date"] = parse_foreign_report_day(row["trade_date"]).isoformat()
        bars.append(out)
    if not bars:
        return {}
    data = native_kline_data(bars)
    for key in tuple(data):
        data.setdefault("_field_provenance", {})[key] = {"origin": "derived", "method": "pinned_uzi_kline_calculation", "source_interface": api,
            "source_fields": ["open", "high", "low", "close", "vol", "trade_date"]}
    _put(data, "ohlcv", bars, api, ["open", "high", "low", "close", "vol", "trade_date"])
    _put(data, "kline_daily", bars, api, ["open", "high", "low", "close", "vol", "trade_date"])
    data.update(ohlcv_adjustment="unadjusted", quote_timezone=str(_ZONES[market]), kline_record_count=len(bars),
                query_window={"start": bars[0]["date"], "end": bars[-1]["date"]})
    return data


def _valuation(q, code, market, historical):
    api, rows = _quotes(q, code, market, 1826)
    history = [{"date": parse_foreign_report_day(row["trade_date"]).isoformat(), "pe": to_float(row.get("pe")), "pb": to_float(row.get("pb"))} for row in rows]
    history = [row for row in history if row["pe"] is not None or row["pb"] is not None]
    data = {}
    if history:
        _put(data, "history", history, api, ["pe", "pb", "trade_date"])
        for field in ("pe", "pb"):
            current = history[-1][field]
            _put(data, field, current, api, [field, "trade_date"])
            values = [row[field] for row in history if row[field] is not None and row[field] > 0]
            if values:
                _put(data, field + "_history", values, api, [field, "trade_date"])
            if values and current is not None and current > 0:
                _put(data, field + "_quantile", sum(value < current for value in values) / len(values) * 100, api,
                     [field, "trade_date"], "native_positive_history_strict_less_percentile")
        data["pe_basis"] = "reported_pe_unspecified"
        data["valuation_date"] = history[-1]["date"]
    if market == "HK":
        indicator_api, indicators = fetch_financial_rows(q, code, market, historical)
        if indicators:
            latest = indicators[-1]
            for source, field in (("pe_ttm", "pe"), ("pb_ttm", "pb"), ("dividend_rate", "dividend_yield")):
                _put(data, field, to_float(latest.get(source)), indicator_api, [source, "end_date"])
            if _present(data.get("pe")):
                data["pe_ttm"] = data["pe"]
                data["pe_basis"] = "TTM_financial_indicator_snapshot"
            if data:
                data["financial_period"] = parse_foreign_report_day(latest["end_date"]).isoformat()
                _put(data, "financial_indicator_raw", latest, indicator_api, ["*"])
    if data:
        data["query_window"] = {"start": (q.target - timedelta(days=1826)).isoformat(), "end": q.target.isoformat()}
    return data


def collect_foreign_dimension(dimension, q, code, market, historical=False):
    """Return a partial native data dictionary, with provenance for the router."""
    market = {"H": "HK", "U": "US", "hk_equity": "HK", "us_equity": "US"}.get(market, market)
    if market not in _ZONES or classify_foreign_ticker(code) != (market, code):
        return {}
    if dimension == "0_basic":
        return _basic(q, code, market, historical)
    if dimension == "1_financials":
        return _financial(q, code, market, historical)
    if dimension == "2_kline":
        return _kline(q, code, market)
    if dimension == "10_valuation":
        return _valuation(q, code, market, historical)
    return {}


def load_foreign_snapshot(*, settings, source_id, symbol, snapshot_type, target_date,
                          historical, cutoff_at=None, history_days=30):
    """Host skill entry point; one credential/client/budget per preferred source."""
    from .tushare_client import create_tushare_client
    from .tushare_dimension_router import DimensionQueries

    route = classify_foreign_ticker(symbol)
    if route is None:
        return {}
    market, code = route
    proxy = source_id == "tushare_proxy"
    client = create_tushare_client(settings.tushare_proxy_token if proxy else settings.tushare_token,
                                  endpoint=settings.tushare_proxy_url if proxy else None,
                                  timeout=settings.tushare_request_timeout_seconds, source_id=source_id)
    q = DimensionQueries(client, target_date)
    q.cutoff_at = cutoff_at
    if snapshot_type == "market":
        kline = collect_foreign_dimension("2_kline", q, code, market, historical)
        basic = collect_foreign_dimension("0_basic", q, code, market, historical)
        if not kline and not basic:
            return {"availability": "provider_unavailable" if q.errors else "no_data"}
        facts = {}
        if basic:
            overview = dict(basic)
            provenance = dict(overview.get("_field_provenance") or {})
            for source, destination in (("name", "security_name"), ("price", "latest_price"), ("change_pct", "pct_change"),
                                        ("turnover", "amount"), ("english_name", "name_en")):
                if source in overview:
                    overview[destination] = overview[source]
                    if source in provenance:
                        provenance[destination] = dict(provenance[source])
            overview["_field_provenance"] = provenance
            facts["market_overview"] = overview
            if basic.get("currency"):
                facts["currency"] = basic["currency"]
        bars = kline.get("ohlcv") or []
        if bars:
            start = target_date - timedelta(days=max(1, history_days))
            bars = [r for r in bars if parse_foreign_report_day(r.get("date")) and parse_foreign_report_day(r["date"]) >= start]
            if bars:
                detail = kline["_field_provenance"]["ohlcv"]
                facts["market_hist"] = {"symbol": code, "normalized_symbol": code, "bars": bars,
                    "latest_bar": dict(bars[-1]), "bar_count": len(bars), "adjust": "unadjusted",
                    "start_date": start.isoformat(), "end_date": target_date.isoformat(),
                    "_field_provenance": {"bars": detail, "latest_bar": detail}}
        facts["native_kline_data"] = kline
    elif snapshot_type == "fundamental":
        native = collect_foreign_dimension("1_financials", q, code, market, historical)
        if not native:
            return {"availability": "provider_unavailable" if q.errors else "no_data"}
        facts = {"symbol": code, "financial_data": native,
                 "financial_health": native.get("financial_health", {}),
                 "financial_units": {"native_monetary_history": "100_million_reporting_currency",
                                     "ratios": "percentage_points_except_current_ratio"}}
        if native.get("currency"):
            facts["currency"] = native["currency"]
        for key, value in native.get("_field_provenance", {}).items():
            if key.startswith("financial_health."):
                facts.setdefault("_field_provenance", {})[key] = dict(value)
        statements = {key: native[f"{source}_raw"] for source, key in (
            ("income", "income"), ("balancesheet", "balance"), ("cashflow", "cash_flow")) if native.get(f"{source}_raw")}
        if statements:
            facts["financial_statements"] = statements
    else:
        return {}
    facts["foreign_source_audit"] = {"interfaces": list(dict.fromkeys(q.interfaces)),
                                    "interface_errors": q.errors, "queries": q.queries,
                                    "publication_cutoff": _cutoff(q).isoformat()}
    return facts
