"""TuShare-first acquisition at the native UZI boundary.

This is a data adapter, not a replacement for UZI's field contracts. Supported
interfaces may cover only part of a dimension: absent fields stay absent and the
caller enriches them from the remaining providers without replacing prior data.
"""
from __future__ import annotations

import logging
import math
import re
from collections import Counter
from datetime import date, datetime, timedelta
from itertools import count
from time import monotonic
from typing import Any
from zoneinfo import ZoneInfo

from research_system.adapters.tushare.queries import QUERY_ERRORS, record_query_failure
from research_system.adapters.vendors.provider_execution import safe_provider_error_type
from research_system.adapters.vendors.tushare_client import create_tushare_client
from research_system.adapters.vendors.tushare_utils import frame_records, tushare_code
from research_system.configuration import Settings

from research_system.common.numbers import scaled_float, to_float

from research_system.common.timeutil import parse_date_prefix_iso

_LOGGER = logging.getLogger(__name__)
_FAILURES = count(1)

# Every collection dimension passes through the same source policy. A source
# may contribute only some fields; the existing lower sources fill the rest.
SUPPORTED_DIMENSIONS = {
    "0_basic": "market", "1_financials": "fundamental", "2_kline": "kline",
    "6_research": "research", "7_industry": "industry", "10_valuation": "valuation",
    "11_governance": "governance", "12_capital_flow": "capital_flow",
    "16_lhb": "lhb", "fund_holders": "fund_holders", "6_fund_holders": "fund_holders",
    "3_macro": "macro", "4_peers": "peers", "5_chain": "chain",
    "8_materials": "materials", "9_futures": "futures", "13_policy": "policy",
    "14_moat": "moat", "15_events": "events", "17_sentiment": "sentiment",
    "18_trap": "trap", "19_contests": "contests", "similar_stocks": "similar_stocks",
}


def has_data(value: Any) -> bool:
    from research_system.contracts.native_fields import native_empty_value

    # Source selection must agree with native validation: a preferred "—" or
    # "N/A" must not prevent an actual value from a lower-priority source.
    return not native_empty_value(value) and (
        not isinstance(value, float) or math.isfinite(value)
    )


def merge_dimension_fields(primary: dict, secondary: dict) -> dict:
    from .provider_execution import observation_conflicts
    if observation_conflicts(primary, secondary):
        return dict(primary)
    from research_system.adapters.tushare.margin import select_margin_observation
    primary, secondary = select_margin_observation(primary, secondary)
    from .holder_count_history import select_holder_observation
    primary, secondary = select_holder_observation(primary, secondary)
    from .institutional_query_budget import select_institutional_observation
    primary, secondary = select_institutional_observation(primary, secondary)
    from .main_fund_flow import select_main_flow_observation
    primary, secondary = select_main_flow_observation(primary, secondary)
    result = dict(primary)
    for key, value in secondary.items():
        if isinstance(result.get(key), dict) and isinstance(value, dict):
            result[key] = merge_dimension_fields(result[key], value)
        elif not has_data(result.get(key)) and has_data(value):
            result[key] = value
    return result


def _paths(data: dict, prefix: str = ""):
    for key, value in data.items():
        path = f"{prefix}.{key}" if prefix else key
        if isinstance(value, dict):
            yield from _paths(value, path)
        elif has_data(value):
            yield path


def compact_date(value) -> str:
    return str(value or "").replace("-", "")[:8]


def select_visible_rows(rows: list[dict], cutoff: date, date_field: str, *, published=False) -> list[dict]:
    end = cutoff.strftime("%Y%m%d")
    result = []
    for row in rows:
        point = compact_date(row.get(date_field))
        if len(point) != 8 or point > end:
            continue
        if published:
            announced = max(compact_date(row.get("f_ann_date")), compact_date(row.get("ann_date")))
            if len(announced) != 8 or announced > end:
                continue
        result.append(row)
    return result


class DimensionQueries:
    cutoff_at: datetime | str | None = None
    institutional_budget_seconds: float
    institutional_coverage: dict[str, object]

    def __init__(self, client, target: date):
        self.client = client
        self.target = target
        self.deadline = monotonic() + 22
        self._foreign_quote_cache: dict[tuple[str, str, str], tuple[date, list[dict[str, object]]]] = {}
        self.request_timeout = getattr(client, "timeout", 15.0)
        self.query_attempts: list[dict[str, Any]] = []
        self.errors: list[dict[str, str]] = []
        self.interfaces: list[str] = []
        self.queries: list[dict[str, Any]] = []

    def rows(self, api: str, *, optional=False, paginate=False, **params) -> list[dict]:
        from .institutional_query_budget import QueryBudgetExceeded
        result = []
        previous = None
        attempt = {"api": api, "status": "started", "requests_sent": 0,
                   "pages_received": 0, "raw_count": 0}
        self.query_attempts.append(attempt)
        try:
            for offset in range(0, 10000, 1000) if paginate else (0,):
                remaining = self.deadline - monotonic()
                if remaining <= 0:
                    raise QueryBudgetExceeded("source budget exceeded")
                if hasattr(type(self.client), "set_timeout"):
                    self.client.set_timeout(min(self.request_timeout, remaining))
                args = {**params, "limit": 1000, "offset": offset} if paginate else params
                self.interfaces.append(api)
                attempt["requests_sent"] += 1
                page = frame_records(self.client.query(api, **args))
                attempt["pages_received"] += 1
                attempt["raw_count"] += len(page)
                self.queries.append({
                    "api": api, "result_count": len(page),
                    "offset": offset if paginate else None,
                    "query_window": {
                        "start": parse_date_prefix_iso(params.get("start_date")),
                        "end": parse_date_prefix_iso(params.get("end_date")),
                    } if params.get("start_date") and params.get("end_date") else None,
                    "period": parse_date_prefix_iso(params.get("period")) if params.get("period") else None,
                    "publication_cutoff": self.target.isoformat(),
                })
                fingerprint = repr(page)
                if page and fingerprint == previous:
                    raise ValueError("pagination repeated page")
                previous = fingerprint
                result.extend(page)
                if not paginate or len(page) < 1000:
                    attempt["status"] = "success"
                    return result
            raise ValueError("pagination limit reached")
        except QUERY_ERRORS as exc:
            # A network timeout while there is still local budget is an
            # interface failure. A timeout capped by this deadline is budget
            # exhaustion, including an interrupted pagination request.
            import requests
            if isinstance(exc, (TimeoutError, requests.Timeout)) and monotonic() >= self.deadline:
                attempt["cause_type"] = safe_provider_error_type(exc)
                exc = QueryBudgetExceeded("source budget exceeded")
            attempt["status"] = "budget_exhausted" if isinstance(exc, QueryBudgetExceeded) else "interface_failed"
            self.errors.append({"api": api, "error_type": safe_provider_error_type(exc)})
            if optional:
                record_query_failure(exc)
                return []
            raise exc


def collect_industry(q: DimensionQueries, ticker: str) -> dict:
    # The API defaults to current members only. A historical date can belong
    # to an earlier classification, so query both generations before applying
    # the membership interval.
    members = [row for is_new in ("Y", "N")
               for row in q.rows("index_member_all", ts_code=ticker,
                                 is_new=is_new, optional=True)]
    boundary = q.target.strftime("%Y%m%d")
    candidates = [row for row in members
                  if str(row.get("ts_code")) == ticker
                  and compact_date(row.get("in_date"))
                  and compact_date(row.get("in_date")) <= boundary
                  and (not row.get("out_date") or compact_date(row.get("out_date")) > boundary)]
    if not candidates:
        return {}
    row = max(candidates, key=lambda value: compact_date(value.get("in_date")))
    industry_code = row.get("l3_code") or row.get("l2_code") or row.get("l1_code")
    data = {"industry": row.get("l3_name") or row.get("l2_name") or row.get("l1_name"),
            "industry_code": industry_code, "classification_version": "SW2021",
            "classification_membership": row,
            "_field_provenance": {"industry": {
                "origin": "direct", "source_interface": "index_member_all",
                "source_fields": ["l3_name", "l2_name", "l1_name", "in_date", "out_date"],
                "classification_system": "SW2021", "industry_code": industry_code,
                "as_of_date": q.target.isoformat(),
            }}}
    if industry_code:
        valuations = q.rows("sw_daily", ts_code=industry_code,
                            start_date=(q.target - timedelta(days=10)).strftime("%Y%m%d"),
                            end_date=boundary, optional=True)
        valuations = [value for value in select_visible_rows(valuations, q.target, "trade_date")
                      if value.get("ts_code") == industry_code
                      and compact_date(value.get("trade_date")) >=
                          (q.target - timedelta(days=10)).strftime("%Y%m%d")]
        if valuations:
            latest = max(valuations, key=lambda value: value["trade_date"])
            data.update(industry_pe=to_float(latest.get("pe")), industry_pb=to_float(latest.get("pb")),
                        industry_valuation_date=parse_date_prefix_iso(latest.get("trade_date")),
                        industry_valuation_basis={"classification_system": "SW2021",
                            "industry_code": industry_code, "industry_name": latest.get("name") or data["industry"],
                            "data_date": parse_date_prefix_iso(latest.get("trade_date")), "source_interface": "sw_daily"})
            data["_field_provenance"].update({field: {
                "origin": "direct", "source_interface": "sw_daily", "source_fields": [source_field],
                **data["industry_valuation_basis"],
            } for field, source_field in (("industry_pe", "pe"), ("industry_pb", "pb"))
                if data[field] is not None})
    return data


def _basic(q: DimensionQueries, ticker: str, historical: bool) -> dict:
    from .tushare_numeric_enrichment import enrich_basic
    rows = q.rows("daily_basic", ts_code=ticker,
                  start_date=(q.target - timedelta(days=15)).strftime("%Y%m%d"),
                  end_date=q.target.strftime("%Y%m%d"), optional=True)
    rows = select_visible_rows(rows, q.target, "trade_date")
    latest = max(rows, key=lambda row: row["trade_date"]) if rows else {}
    data = {"code": ticker.split(".", 1)[0], "price": to_float(latest.get("close")),
            "pe_ttm": to_float(latest.get("pe_ttm")), "pb": to_float(latest.get("pb")),
            "market_cap_raw": scaled_float(latest.get("total_mv"), 10000),
            "circulating_cap_raw": scaled_float(latest.get("circ_mv"), 10000),
            "total_shares": scaled_float(latest.get("total_share"), 10000),
            "observed_at": parse_date_prefix_iso(latest["trade_date"]) + "T15:00:00+08:00" if latest else None, "currency": "CNY"}
    basic = q.rows("stock_basic", ts_code=ticker, fields="ts_code,name,fullname,enname,list_date,act_name", optional=True)
    if basic:
        data["listed_date"] = parse_date_prefix_iso(basic[0].get("list_date"))
        # Keep these low-frequency profile fields, as the native UZI fetcher
        # does. Historical quote/name/classification filtering is unchanged.
        data.update(full_name=basic[0].get("fullname"),
                    actual_controller=basic[0].get("act_name"))
        if not historical:
            data["name"] = basic[0].get("name")
    if historical:
        names = q.rows("namechange", ts_code=ticker, optional=True)
        bound = q.target.strftime("%Y%m%d")
        names = [r for r in names if compact_date(r.get("start_date")) <= bound
                 and (not r.get("end_date") or compact_date(r["end_date"]) >= bound)
                 and r.get("ann_date") and compact_date(r["ann_date"]) <= bound]
        if names:
            data["name"] = max(names, key=lambda r: r.get("start_date", "")).get("name")
    industry = collect_industry(q, ticker)
    if industry:
        data.update({key: industry[key] for key in ("industry", "classification_version", "industry_code")})
    indicators = q.rows("fina_indicator", ts_code=ticker, start_date=f"{q.target.year - 2}0101", end_date=q.target.strftime("%Y%m%d"),
                        fields="ts_code,ann_date,end_date,eps,bps", optional=True)
    indicators = select_visible_rows(indicators, q.target, "end_date", published=True)
    if indicators:
        latest_indicator = max(indicators, key=lambda row: (str(row.get("end_date")), str(row.get("ann_date"))))
        data["eps"] = to_float(latest_indicator.get("eps"))
    data["_tushare_daily_basic"] = latest
    data["_tushare_stock_basic"] = basic[0] if basic else {}
    data["_tushare_indicator_rows"] = indicators
    data = enrich_basic(q, ticker, historical, data)
    return data if any(has_data(data.get(k)) for k in ("name", "price", "industry", "pe_ttm", "pb", "eps", "listed_date", "full_name", "actual_controller")) else {}


def _valuation(q: DimensionQueries, ticker: str) -> dict:
    from .tushare_numeric_enrichment import enrich_valuation
    start = q.target - timedelta(days=1826)
    rows = select_visible_rows(q.rows("daily_basic", ts_code=ticker, start_date=start.strftime("%Y%m%d"),
                           end_date=q.target.strftime("%Y%m%d"), paginate=True, optional=True), q.target, "trade_date")
    rows = [row for row in rows if compact_date(row.get("trade_date")) >= start.strftime("%Y%m%d")]
    rows = sorted({row["trade_date"]: row for row in rows}.values(), key=lambda row: row["trade_date"])
    # An unavailable PE/PB history must not suppress independently available
    # industry valuations or the income input for native DCF.
    latest = rows[-1] if rows else {}
    history = [{"date": parse_date_prefix_iso(r["trade_date"]), "pe_ttm": to_float(r.get("pe_ttm")), "pb": to_float(r.get("pb"))} for r in rows]
    pe, pb = to_float(latest.get("pe_ttm")), to_float(latest.get("pb"))
    def percentile(key, current):
        values = [r[key] for r in history if r[key] is not None and r[key] > 0]
        return round(sum(value < current for value in values) / len(values) * 100, 4) if values and current is not None else None
    pe_q, pb_q = percentile("pe_ttm", pe), percentile("pb", pb)
    industry = collect_industry(q, ticker)
    data = {"pe": pe, "pb": pb, "pe_ttm": pe, "pe_basis": "TTM", "history": history,
            "pe_history": [r["pe_ttm"] for r in history if r["pe_ttm"] is not None and r["pe_ttm"] > 0],
            "pe_quantile": pe_q, "pb_quantile": pb_q, "percentiles": {"pe": pe_q, "pb": pb_q},
            "shares_outstanding": scaled_float(latest.get("total_share"), 10000),
            "query_window": {"start": start.isoformat(), "end": q.target.isoformat()},
            "_tushare_daily_basic": latest, **industry}
    return enrich_valuation(q, ticker, data)


def _research(q: DimensionQueries, ticker: str) -> dict:
    start = q.target - timedelta(days=365)
    rows = select_visible_rows(q.rows("report_rc", ts_code=ticker,
                           start_date=start.strftime("%Y%m%d"),
                           end_date=q.target.strftime("%Y%m%d"), paginate=True, optional=True), q.target, "report_date")
    rows = [row for row in rows if compact_date(row.get("report_date")) >= start.strftime("%Y%m%d")]
    if not rows:
        from .tushare_numeric_enrichment import enrich_research
        return enrich_research(q, ticker, {})
    key = lambda r: tuple(str(r.get(k) or "") for k in ("report_date", "org_name", "report_title", "author_name"))
    unique = {key(row): row for row in sorted(rows, key=lambda r: str(r.get("quarter", "")))}
    reports = sorted(unique.values(), key=lambda row: str(row["report_date"]), reverse=True)
    ratings = Counter(str(row["rating"]) for row in reports if has_data(row.get("rating")))
    brokers = sorted({str(row["org_name"]) for row in reports if has_data(row.get("org_name"))})
    def mean(field, quarter, digits):
        forecast = {key(row): row for row in rows if str(row.get("quarter")) == quarter}
        values = [to_float(row.get(field)) for row in forecast.values()]
        values = [value for value in values if value is not None and value > 0]
        return round(sum(values) / len(values), digits) if values else None
    forecast_year = q.target.year
    eps, pe = mean("eps", f"{forecast_year}Q4", 2), mean("pe", f"{forecast_year}Q4", 1)
    recent = [{"date": parse_date_prefix_iso(r["report_date"]), "title": r.get("report_title"), "broker": r.get("org_name"),
               "rating": r.get("rating"), "author": r.get("author_name")} for r in reports[:10]]
    data = {"report_count": len(reports), "coverage": f"{len(brokers)} 家", "coverage_count": len(brokers),
            "rating_distribution": dict(ratings), "brokers": brokers, "recent_reports": recent,
            "reports": reports, f"consensus_eps_{forecast_year}": eps, f"consensus_pe_{forecast_year}": pe,
            f"consensus_eps_{forecast_year + 1}": mean("eps", f"{forecast_year + 1}Q4", 2),
            "forecast_year": forecast_year}
    data["query_window"] = {"start": (q.target - timedelta(days=365)).isoformat(), "end": q.target.isoformat()}
    if ratings:
        data["buy_rating_pct"] = round(sum(count for rating, count in ratings.items() if "买入" in rating or "增持" in rating) / sum(ratings.values()) * 100)
        data["rating"] = " / ".join(f"{rating} {count}" for rating, count in ratings.items())
    if eps is not None and pe is not None:
        data["target_price_avg"] = round(eps * pe, 2)
        data["target_price_basis"] = f"{forecast_year}Q4 consensus EPS × PE; calculated estimate, not broker target quote"
    data["_tushare_report_rows"] = rows
    from .tushare_numeric_enrichment import enrich_research
    return enrich_research(q, ticker, data)


def collect_governance(q: DimensionQueries, ticker: str, historical: bool) -> dict:
    from .controller_pledge import derive_controller_pledge

    # Shareholder disclosures supply personal ratios. Company statistics may
    # separately prove/infer a no-outstanding status, never a personal ratio.
    before_basic = len(q.errors)
    basic = q.rows("stock_basic", ts_code=ticker,
                   fields="ts_code,name,act_name,act_ent_type", optional=True)
    basic_status = "failed" if len(q.errors) > before_basic else "success"
    before_detail = len(q.errors)
    details = q.rows("pledge_detail", ts_code=ticker,
                     end_date=q.target.strftime("%Y%m%d"), optional=True, paginate=True)
    detail_status = "failed" if len(q.errors) > before_detail else "success"
    data = derive_controller_pledge(basic, details, ticker=ticker, cutoff=q.target)
    from research_system.adapters.tushare.pledge import enrich_pledge_status
    data = enrich_pledge_status(q, ticker, data, detail_query_status=detail_status)
    coverage = data["controller_pledge_coverage"]
    coverage["basic_query_status"] = basic_status
    if basic_status == "failed" and not data.get("pledge"):
        coverage.update(status="missing", status_category="query_failed",
                        reason="controller_identity_query_failed")
        coverage["failed_queries"] = sorted(set(coverage.get("failed_queries", [])) | {"stock_basic"})
    start = (q.target - timedelta(days=365)).strftime("%Y%m%d")
    before_trades = len(q.errors)
    raw_trades = select_visible_rows(q.rows("stk_holdertrade", ts_code=ticker, start_date=start,
                                 end_date=q.target.strftime("%Y%m%d"), paginate=True, optional=True), q.target, "ann_date")
    trades_status = "failed" if len(q.errors) > before_trades else "success"
    raw_trades = [row for row in raw_trades if compact_date(row.get("ann_date")) >= start]
    raw_trades = list({repr(sorted(row.items())): row for row in raw_trades}.values())
    executive_trades = [
        row for row in raw_trades
        if str(row.get("holder_type") or "").strip().upper() == "G"
    ]
    in_vol = sum(to_float(row.get("change_vol")) or 0.0 for row in executive_trades if str(row.get("in_de") or "").upper() == "IN")
    de_vol = sum(to_float(row.get("change_vol")) or 0.0 for row in executive_trades if str(row.get("in_de") or "").upper() == "DE")
    net_direction = (
        "net_buy" if in_vol > de_vol else "net_sell" if de_vol > in_vol else "neutral"
    ) if executive_trades else "no_executive_trades"
    data.update(
        ownership_changes=raw_trades,
        insider_trades_1y=executive_trades,
        insider_trades_coverage={
            "policy": "executive_holder_type_g_v1",
            "source_interface": "stk_holdertrade",
            "filter": "holder_type == 'G'",
            "start": parse_date_prefix_iso(start),
            "end": q.target.isoformat(),
            "query_status": trades_status,
            "total_holder_trades_count": len(raw_trades),
            "executive_trades_count": len(executive_trades),
            "non_executive_excluded_count": len(raw_trades) - len(executive_trades),
            "executive_in_vol": in_vol,
            "executive_de_vol": de_vol,
            "net_direction": net_direction,
        },
    )
    from .tushare_numeric_enrichment import enrich_governance
    return enrich_governance(q, ticker, historical, data)


def collect_fund_holders(q: DimensionQueries, ticker: str, historical: bool = False) -> dict:
    bound = q.target.strftime("%Y%m%d")
    quarters = sorted((f"{year}{suffix}" for year in range(q.target.year - 1, q.target.year + 1)
                       for suffix in ("0331", "0630", "0930", "1231") if f"{year}{suffix}" <= bound), reverse=True)
    holdings = []
    for quarter in quarters[:3]:
        rows = q.rows("fund_portfolio", symbol=ticker, period=quarter, paginate=True)
        holdings = [row for row in select_visible_rows(rows, q.target, "end_date", published=True)
                    if str(row.get("symbol")) == ticker]
        if holdings:
            break
    if not holdings:
        return {}
    period = max(str(row["end_date"]) for row in holdings)
    holdings = [row for row in holdings if str(row["end_date"]) == period]
    holdings = list({str(row.get("ts_code")): row for row in sorted(holdings, key=lambda row: str(row.get("ann_date") or ""))}.values())
    # Raw holdings include passive funds. Do not label them an active Top100 or
    # fabricate manager/NAV statistics without those independent source queries.
    funds = [{"fund_code": str(row.get("ts_code") or ""), "holding_value": to_float(row.get("mkv")),
              "holding_amount": to_float(row.get("amount")), "position_pct": to_float(row.get("stk_mkv_ratio")),
              "reporting_period": parse_date_prefix_iso(row.get("end_date")), "ann_date": parse_date_prefix_iso(row.get("ann_date"))} for row in holdings]
    data = {"reporting_period": parse_date_prefix_iso(period), "total_funds_holding": len(funds), "funds": funds,
            "holdings_scope": "all reported funds, active/passive classification not established",
            "fund_portfolio_raw": holdings}
    from .tushare_fund_holders_enrichment import enrich_fund_holders
    return enrich_fund_holders(q, ticker, data, historical=historical)


def collect_capital_flow(q: DimensionQueries, ticker: str) -> dict:
    from research_system.adapters.tushare.margin import collect_margin
    margin_data = collect_margin(q, ticker)
    start = (q.target - timedelta(days=60)).strftime("%Y%m%d")
    end = q.target.strftime("%Y%m%d")
    rows = q.rows("moneyflow_dc", ts_code=ticker, start_date=start, end_date=end, optional=True)
    flow_source = "moneyflow_dc.net_amount"
    if not rows:
        rows = q.rows("moneyflow", ts_code=ticker, start_date=start, end_date=end, optional=True)
        flow_source = "moneyflow.large_and_extra_large_net_amount"
    flows = []
    for row in select_visible_rows(rows, q.target, "trade_date"):
        if compact_date(row.get("trade_date")) < start:
            continue
        if flow_source.startswith("moneyflow_dc"):
            main_amount = scaled_float(row.get("net_amount"), 10000)
        else:
            components = [to_float(row.get(field)) for field in ("buy_lg_amount", "buy_elg_amount", "sell_lg_amount", "sell_elg_amount")]
            main_amount = ((components[0] + components[1] - components[2] - components[3]) * 10000
                           if all(value is not None for value in components) else None)
        if main_amount is not None:
            flows.append({"日期": parse_date_prefix_iso(row["trade_date"]), "date": parse_date_prefix_iso(row["trade_date"]),
                          "主力净流入": main_amount, "main_net_inflow": main_amount,
                          "amount_unit": "CNY", "source_metric": flow_source})
    flows = sorted({row["date"]: row for row in flows}.values(), key=lambda row: row["date"])[-20:]
    data = margin_data
    if flows:
        data.update(money_flow=flows, main_fund_flow_20d=flows, recent_flows=flows,
                    latest_flow=flows[-1], main_20d=f"{sum(row['主力净流入'] for row in flows) / 1e8:+.2f}亿")
    from .holder_count_history import collect_holder_history
    holder_data = collect_holder_history(q, ticker)
    provenance = {**data.get("_field_provenance", {}), **holder_data.pop("_field_provenance", {})}
    data.update(holder_data)
    data["_field_provenance"] = provenance
    if data:
        data["query_window"] = {"start": parse_date_prefix_iso(start), "end": q.target.isoformat()}
    from research_system.adapters.tushare.capital_enrichment import enrich_capital_flow
    enriched = enrich_capital_flow(q, ticker, data)
    diagnostics = {"margin_coverage", "holder_count_coverage", "capital_flow_coverage", "query_window", "_field_provenance"}
    # Failure diagnostics alone must not select an endpoint as an available source.
    from .main_fund_flow import normalize_main_fund_flow
    return normalize_main_fund_flow(enriched, as_of_date=q.target) if any(
        has_data(value) for key, value in enriched.items() if key not in diagnostics
    ) else {}


def _core(dimension: str, ticker: str, token: str, endpoint: str | None, timeout: float, source_id: str, target: date) -> dict:
    kwargs = {"endpoint": endpoint, "timeout": timeout, "source_id": source_id}
    if dimension == "1_financials":
        from research_system.adapters.tushare.fundamental import (
            TuShareFundamentalAdapter,
        )
        facts = TuShareFundamentalAdapter(token, **kwargs).get_fundamental_snapshot(symbol=ticker, as_of_date=target)
        return dict(facts.get("financial_data") or {})
    if dimension == "2_kline":
        from research_system.adapters.finance import finance
        from research_system.adapters.tushare.market import TuShareMarketAdapter

        parse_historical_facts = finance.dimensions.parse_historical_facts
        history = TuShareMarketAdapter(token, **kwargs).get_market_snapshot(
            symbol=ticker, start_date=(target - timedelta(days=550)).strftime("%Y%m%d"),
            end_date=target.strftime("%Y%m%d"), adjust="qfq")
        from .uzi_kline_projection import rolling_price_changes

        data = parse_historical_facts("kline", {"history": history})
        data.update(rolling_price_changes(history["bars"], as_of_date=target))
        adjustment = history["price_adjustment"]
        provenance = data.setdefault("_field_provenance", {})
        price_source = {
            "origin": "derived", "source_interface": "daily+adj_factor",
            "source_fields": ["daily.open", "daily.high", "daily.low", "daily.close", "daily.vol", "adj_factor.adj_factor"],
            "adjustment": "qfq", "adjustment_anchor_date": adjustment["anchor_date"],
            "adjustment_anchor_factor": adjustment["anchor_factor"],
        }
        for field in ("ohlcv", "kline_daily"):
            provenance[field] = {**price_source, "method": adjustment["method"]}
        for field in ("indicators", "stage", "ma_align", "macd", "rsi", "ma5", "ma20", "ma60", "ma200",
                      "candles_60d", "ma20_60d", "ma60_60d", "close_60d", "kline_stats"):
            if has_data(data.get(field)):
                provenance[field] = {**price_source, "method": "pinned_uzi_kline_calculation_on_qfq_prices"}
        for field in ("price_change_1m", "price_change_3m"):
            if field in provenance:
                provenance[field] = {**price_source, **provenance[field],
                                     "source_interface": "daily+adj_factor"}
        data["query_window"] = {"start": history["start_date"], "end": history["end_date"]}
        if history.get("unadjusted_bars"):
            data["_unadjusted_ohlcv"] = history["unadjusted_bars"]
        return data
    if dimension == "16_lhb":
        from research_system.adapters.tushare.lhb import TuShareLHBAdapter
        facts = TuShareLHBAdapter(token, **kwargs).get_lhb_snapshot(symbol=ticker, as_of_date=target)
        return facts
    return {}


def collect_preferred_dimension(
    dimension: str, ticker: str, *, as_of_date: date | str | None = None,
    settings: Settings | None = None, dependencies=None, trace: list | None = None,
) -> dict | None:
    settings = settings or Settings.from_env()
    attempts = trace if trace is not None else []
    if dimension == "12_capital_flow" and re.fullmatch(
        r"(?:[03648]\d{5}|920\d{3})(?:\.(?:SH|SZ|BJ))?", str(ticker or "").strip().upper()
    ):
        # One corrected source chain for native/full runs, scoped collection
        # and historical backfill; never reintroduce native all-market rows.
        from research_system.adapters.finance import finance

        from .provider_registry import VendorProviderRegistry

        CapitalFlowSnapshotSkill = finance.dimensions.capital_flow
        target = date.fromisoformat(str(as_of_date)[:10]) if isinstance(as_of_date, str) else as_of_date
        snapshot = CapitalFlowSnapshotSkill(VendorProviderRegistry(settings)).run(
            query="资金流", symbol=ticker, as_of_date=target,
            cutoff_at=(dependencies or {}).get("_tushare_cutoff_at"))
        attempts.extend(snapshot.get("source_trace") or [])
        facts = {key: value for key, value in (snapshot.get("facts") or {}).items()
                 if key not in {"availability", "message", "data_gap"}}
        result = {"data": facts, "source": snapshot["source"]["source_id"], "_source": snapshot["source"],
                  "field_sources": snapshot.get("field_sources") or {}, "_source_trace": list(attempts),
                  "_pipeline": {"quality": "partial"}}
        # The margin coverage marker prevents incompatible native backfill.
        # Let the native field contract assess any other fields it recovers;
        # an upstream failure must not poison successfully recovered facts.
        return result
    if dimension == "16_lhb":
        # Route all LHB observations through the same corrected source chain.
        # Returning a failure envelope prevents the old sell-only native leaf
        # from reintroducing seat-count semantics after all sources fail.
        from research_system.adapters.vendors.provider_registry import VendorProviderRegistry
        from research_system.adapters.finance import finance

        LHBSnapshotSkill = finance.dimensions.lhb
        target = date.fromisoformat(str(as_of_date)[:10]) if isinstance(as_of_date, str) else as_of_date
        snapshot = LHBSnapshotSkill(VendorProviderRegistry(settings)).run(
            query="龙虎榜", symbol=ticker, as_of_date=target, dependencies=dependencies,
        )
        facts = snapshot.get("facts") or {}
        attempts.extend(snapshot.get("source_trace") or [])
        result = {"data": facts, "source": snapshot["source"]["source_id"],
                  "_source": snapshot["source"], "field_sources": snapshot.get("field_sources") or {},
                  "_source_trace": list(attempts)}
        if facts.get("availability") != "available":
            result["error"] = "LHB observation coverage is incomplete"
        return result
    endpoints = [
        ("tushare_proxy", settings.tushare_proxy_token, settings.tushare_proxy_url),
        ("tushare", settings.tushare_token, None),
    ]
    endpoints = [(source, token, endpoint) for source, token, endpoint in endpoints if token and (source != "tushare_proxy" or endpoint)]
    historical = as_of_date is not None
    target = date.fromisoformat(str(as_of_date)[:10]) if isinstance(as_of_date, str) else as_of_date or date.today()
    raw = str(ticker or "").strip().upper()
    valid_stock = bool(re.fullmatch(r"(?:[03648]\d{5}|920\d{3})(?:\.(?:SH|SZ|BJ))?", raw))
    managed_valuation = dimension == "10_valuation" and valid_stock
    managed_governance = dimension == "11_governance" and valid_stock
    if not endpoints and not (managed_valuation or managed_governance):
        return None
    if (managed_valuation or dimension == "11_governance") and as_of_date is None:
        target = datetime.now(ZoneInfo("Asia/Shanghai")).date()
    from ..tushare.foreign_equity import (
        classify_foreign_ticker,
        collect_foreign_dimension,
    )

    foreign = classify_foreign_ticker(raw) if not valid_stock else None
    foreign_supported = foreign is not None and dimension in {"0_basic", "1_financials", "2_kline", "10_valuation"}
    suffix = SUPPORTED_DIMENSIONS.get(dimension)
    if not suffix or not (valid_stock or foreign_supported) or dimension == "19_contests":
        for source, _, _ in endpoints:
            attempts.append({"source_id": source, "provider_id": f"{source}_{suffix or dimension}",
                             "status": "not_supported", "dimension": dimension,
                             "reason": "unknown_dimension" if not suffix else
                             "no_equivalent_api" if dimension == "19_contests" else "market_not_supported"})
        return None
    code = foreign[1] if foreign_supported else tushare_code(raw)
    merged: dict = {}
    field_sources: dict[str, str | dict[str, Any]] = {}
    primary_source = None
    unadjusted_ohlcv: list[dict[str, Any]] | None = None
    for source, token, endpoint in endpoints:
        provider_id = f"{source}_{suffix}"
        source_started = monotonic()
        query = None

        def _timing_meta() -> dict[str, Any]:
            meta: dict[str, Any] = {"elapsed_ms": round((monotonic() - source_started) * 1000.0, 1)}
            try:
                from research_system.adapters.finance import finance

                SOURCE_DEADLINE = finance.native_sources.SOURCE_DEADLINE
                wd = SOURCE_DEADLINE.get()
                if wd is not None:
                    meta["wave_deadline_remaining_s"] = round(float(wd) - monotonic(), 2)
            except (ImportError, LookupError, ValueError, TypeError, OverflowError) as exc:
                _LOGGER.warning("tushare.timing deadline unavailable type=%s", type(exc).__name__)
            return meta

        try:
            client = create_tushare_client(token, endpoint=endpoint,
                                          timeout=settings.tushare_request_timeout_seconds, source_id=source)
            query = DimensionQueries(client, target)
            query.cutoff_at = (dependencies or {}).get("_tushare_cutoff_at")
            if dimension == "11_governance":
                # Complete weekly-statistic pagination/date discovery needs a
                # bounded allowance; keep the outer collection deadline intact.
                from .uzi_request_timeout import remaining_request_budget
                remaining = remaining_request_budget()
                source_limit = 45.0 if source == "tushare_proxy" else 30.0
                # Reserve budget for CNINFO PDF review plus serialization so
                # the 120s worker process limit is never exceeded.
                budget = min(source_limit, max(0.0, remaining - 100.0)) if remaining is not None else source_limit
                try:
                    from research_system.adapters.finance import finance

                    SOURCE_DEADLINE = finance.native_sources.SOURCE_DEADLINE
                    worker_deadline = SOURCE_DEADLINE.get()
                    if worker_deadline is not None:
                        budget = min(budget, 28.0 if source == "tushare_proxy" else 20.0, max(0.0, worker_deadline - monotonic() - 55.0))
                except (ImportError, LookupError, ValueError, TypeError, OverflowError) as exc:
                    _LOGGER.warning("tushare.governance deadline unavailable type=%s", type(exc).__name__)
                query.deadline = monotonic() + budget
            if managed_valuation:
                # Leave a usable budget for the final CNInfo source within the
                # shared collection deadline, including on two slow endpoints.
                from .uzi_request_timeout import remaining_request_budget
                remaining = remaining_request_budget()
                budget = min(12.0, max(0.0, remaining - 10.5)) if remaining is not None else 12.0
                query.deadline = min(query.deadline, monotonic() + budget)
            if foreign_supported:
                data = collect_foreign_dimension(dimension, query, code, foreign[0], historical)
            elif dimension == "0_basic":
                data = _basic(query, code, historical)
            elif dimension == "10_valuation":
                data = _valuation(query, code)
            elif dimension == "6_research":
                data = _research(query, code)
            elif dimension == "7_industry":
                data = collect_industry(query, code)
            elif dimension == "11_governance":
                data = collect_governance(query, code, historical)
            elif dimension in {"fund_holders", "6_fund_holders"}:
                data = collect_fund_holders(query, code, historical=historical)
            elif dimension == "12_capital_flow":
                data = collect_capital_flow(query, code)
            elif dimension in {"3_macro", "4_peers", "5_chain", "14_moat", "similar_stocks"}:
                from .tushare_context_adapter import collect_context_dimension
                data = collect_context_dimension(dimension, query, code, dependencies=dependencies, historical=historical)
            elif dimension in {"13_policy", "15_events", "17_sentiment"}:
                from .tushare_text_adapter import collect_text_dimension
                data = collect_text_dimension(dimension, query, code, dependencies=dependencies, historical=historical)
            elif dimension in {"8_materials", "9_futures"}:
                from ..tushare.commodity import collect_commodity_dimension
                mat_cov: dict[str, Any] = {}
                data = collect_commodity_dimension(dimension, query, code, dependencies=dependencies, historical=historical, _coverage_out=mat_cov)
                materials_all_covered = bool(mat_cov.get("all_covered", False))
            elif dimension == "18_trap":
                from ..tushare.commodity import collect_trap_inputs
                data = collect_trap_inputs(query, code, dependencies=dependencies, historical=historical)
            else:
                data = _core(dimension, code, token, endpoint, settings.tushare_request_timeout_seconds, source, target)
                if dimension == "2_kline":
                    query.interfaces.extend(("daily", "adj_factor"))
            if dimension == "2_kline" and not foreign_supported:
                from research_system.adapters.tushare.kline import enrich_kline
                data = enrich_kline(query, code, data)
            if managed_valuation:
                from .uzi_valuation_sources import prepare_tushare_observation, INDUSTRY_OBSERVATION, FIELDS, positive
                data = prepare_tushare_observation(data, target)
                if positive(merged.get("industry_pe")):
                    # Never fill one provider's PE basis with another provider's
                    # classification, date, or industry PB.
                    data = {key: value for key, value in data.items() if key not in INDUSTRY_OBSERVATION}
                elif positive(data.get("industry_pe")):
                    merged = {key: value for key, value in merged.items() if key not in INDUSTRY_OBSERVATION}
                    field_sources = {key: value for key, value in field_sources.items()
                                     if key.split(".")[0] not in INDUSTRY_OBSERVATION}
                if not any(has_data(data.get(key)) for key in FIELDS):
                    data = {}
            if dimension == "11_governance":
                from .chairman_disclosures import GROUP as chairman_group
                # A lower source's complete observation replaces the earlier
                # insufficient terms and coverage together, never recursively.
                if has_data(merged.get("chairman_turnover")):
                    data = {key: value for key, value in data.items() if key not in chairman_group}
                elif has_data(data.get("chairman_turnover")):
                    merged = {key: value for key, value in merged.items() if key not in chairman_group}
                    field_sources = {key: value for key, value in field_sources.items()
                                     if key.split(".")[0] not in chairman_group}
                # Identity, numerator, denominator, ratio and coverage belong
                # to one endpoint observation. Never recursively splice them.
                group = {"pledge", "pledges", "controller", "actual_controller",
                         "controller_pledge_coverage"}
                if has_data(merged.get("pledge")) or (
                    not has_data(data.get("pledge")) and merged.get("controller_pledge_coverage")
                ):
                    data = {key: value for key, value in data.items() if key not in group}
                elif has_data(data.get("pledge")):
                    merged = {key: value for key, value in merged.items() if key not in group}
                    field_sources = {key: value for key, value in field_sources.items()
                                     if key.split(".")[0] not in group}
                insider_group = {"insider_trades_1y", "insider", "insider_trades_coverage"}
                merged_insider_ok = (merged.get("insider_trades_coverage") or {}).get("query_status") == "success"
                data_insider_ok = (data.get("insider_trades_coverage") or {}).get("query_status") == "success"
                if merged_insider_ok:
                    data = {key: value for key, value in data.items() if key not in insider_group}
                elif data_insider_ok:
                    merged = {key: value for key, value in merged.items() if key not in insider_group}
                    field_sources = {key: value for key, value in field_sources.items()
                                     if key.split(".")[0] not in insider_group}
            provenance = data.pop("_field_provenance", {}) if data else {}
            extracted_unadjusted = data.pop("_unadjusted_ohlcv", None) if data else None
            if isinstance(extracted_unadjusted, list) and extracted_unadjusted and unadjusted_ohlcv is None:
                unadjusted_ohlcv = extracted_unadjusted
            if dimension == "2_kline":
                for field in ("indicators", "stage", "ma_align", "macd", "rsi", "ma5", "ma20", "ma60", "ma200",
                              "candles_60d", "ma20_60d", "ma60_60d", "close_60d", "kline_stats"):
                    if has_data(data.get(field)):
                        provenance.setdefault(field, {"origin": "derived", "method": "pinned_uzi_kline_calculation",
                            "source_interface": "daily", "source_fields": ["daily.open", "daily.high", "daily.low", "daily.close", "daily.vol"]})
            if not data or not any(has_data(value) for value in data.values()):
                attempts.append({"source_id": source, "provider_id": provider_id,
                                 "status": "provider_unavailable" if query.errors else "no_data",
                                 "interfaces": sorted(set(query.interfaces)),
                                 "interface_errors": query.errors, "queries": query.queries, **_timing_meta()})
                continue
            if data.get("observation_status") == "verified_empty":
                attempts.append({"source_id": source, "provider_id": provider_id, "status": "available",
                                 "coverage": "verified_empty", **_timing_meta()})
                if not merged:
                    merged = data
                    field_sources = {path: provider_id for path in data}
                    primary_source = source
                    break
                # A lower-priority zero-event observation cannot overwrite or
                # be combined with higher-priority observed events.
                continue
            if dimension == "9_futures" and has_data(data.get("inventory")) and not has_data(merged.get("inventory")):
                # Replace the whole observation, not a subtotal from one source
                # merged with another source's registered quantity/date/unit.
                group = {"inventory", "inventory_detail", "inventory_policy", "inventory_status"}
                for key in group:
                    merged.pop(key, None)
                for path in list(field_sources):
                    if path.split(".")[0] in group:
                        del field_sources[path]
            before = set(_paths(merged))
            merged = merge_dimension_fields(merged, data)
            if (
                dimension == "11_governance"
                and (merged.get("insider_trades_coverage") or {}).get("query_status") == "success"
                and "insider_trades_1y" not in merged
            ):
                merged["insider_trades_1y"] = []
            for path in set(_paths(merged)) - before:
                from .provider_execution import find_field_provenance
                detail = find_field_provenance(provenance, path)
                if isinstance(detail, dict):
                    field_sources[path] = {"provider": provider_id, **detail}
                    continue
                field_sources[path] = (
                    {"provider": provider_id, "origin": "derived",
                     "method": "arithmetic_mean", "source_interface": "fut_daily",
                     "source_fields": ["materials_detail[].trend_pct_12m"]}
                    if dimension == "8_materials" and (
                        path == "price_trend" or path.startswith("price_trend_details.")
                    ) else provider_id
                )
            primary_source = primary_source or source
            attempts.append({"source_id": source, "provider_id": provider_id, "status": "available",
                             "coverage": "partial", "interfaces": sorted(set(query.interfaces)),
                             "interface_errors": query.errors, "queries": query.queries, **_timing_meta(),
                             **({"query_window": data["query_window"]} if data.get("query_window") else {})})
            if managed_valuation:
                from .uzi_valuation_sources import complete
                if complete(merged):
                    attempts[-1]["coverage"] = "full"
                    break
            if dimension == "9_futures" and all(has_data(merged.get(field)) for field in ("linked_contract", "price_trend", "inventory")):
                break
            if dimension == "8_materials" and locals().get("materials_all_covered") and all(has_data(merged.get(field)) for field in ("core_material", "price_trend")):
                break
        except Exception as exc:  # noqa: BLE001 - isolate each dimension source so the next one can supply missing facts
            _LOGGER.error("tushare.dimension failed type=%s count=%d", type(exc).__name__, next(_FAILURES))
            attempts.append({"source_id": source, "provider_id": provider_id, "status": "provider_unavailable",
                             "error_type": safe_provider_error_type(exc), **_timing_meta()})
    if managed_valuation:
        from .uzi_valuation_sources import complete_cninfo, complete, POLICY
        merged, field_sources, acquired_cninfo = complete_cninfo(
            merged, field_sources, ticker=code, target=target, trace=attempts)
        primary_source = primary_source or ("akshare_cninfo" if acquired_cninfo else "valuation_source_chain")
    if managed_governance:
        from .chairman_disclosures import complete_cninfo, POLICY as CHAIRMAN_POLICY
        merged, field_sources, acquired_chairman = complete_cninfo(
            merged, field_sources, ticker=code, target=target, trace=attempts)
        if merged:
            merged["chairman_source_policy"] = CHAIRMAN_POLICY
        if acquired_chairman:
            primary_source = primary_source or "cninfo"
    if not merged and not managed_valuation:
        return None
    if dimension in {"fund_holders", "6_fund_holders"}:
        from .tushare_fund_holders_enrichment import finalize_fund_holders
        merged = finalize_fund_holders(merged)
    return {"ticker": code, "market": foreign[0] if foreign_supported else "A", "data": merged, "source": f"{primary_source}:{suffix}",
            "fallback": False, "_source": {"provider_id": f"{primary_source}_{suffix}", "source_id": primary_source, "vendor": primary_source},
            "_source_trace": list(attempts), "field_sources": field_sources,
            **({"_unadjusted_ohlcv": unadjusted_ohlcv} if unadjusted_ohlcv else {}),
            **({"_valuation_source_policy": POLICY} if managed_valuation else {}),
            "_pipeline": {"dim_key": dimension, "quality": "complete" if merged.get("observation_status") == "verified_empty" or (managed_valuation and complete(merged)) or (managed_governance and all(has_data(merged.get(key)) for key in ("pledge", "insider_trades_1y", "chairman_turnover"))) else "partial", "data_gaps": [],
                          "coverage_note": "Preferred sources acquired; native sources may enrich remaining fields"}}


__all__ = [
    "SUPPORTED_DIMENSIONS",
    "DimensionQueries",
    "collect_capital_flow",
    "collect_fund_holders",
    "collect_governance",
    "collect_industry",
    "collect_preferred_dimension",
    "compact_date",
    "merge_dimension_fields",
    "select_visible_rows",
]
