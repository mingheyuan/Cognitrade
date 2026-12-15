"""Observed management, broker reports, same-period comparisons and industry hypotheses."""

from __future__ import annotations

import ast
import itertools
from copy import deepcopy
from datetime import timedelta
from functools import lru_cache
from pathlib import Path
from typing import TypedDict, cast
from urllib.parse import urlsplit

from research_system.adapters.tushare.numeric import (
    MarketQueries,
    Provenance,
    Row,
    has_observation,
    is_chairman_role,
    put_observation,
    read_optional_rows,
    select_financial_rows,
)
from research_system.adapters.tushare.queries import Rows
from research_system.common.numbers import to_float, to_positive_float
from research_system.common.timeutil import parse_calendar_iso, parse_calendar_key


class _Term(TypedDict):
    name: str
    title: str
    begin_date: str
    ann_date: str
    end_date: str | None


def _chairman_terms(q: MarketQueries, code: str, cutoff: str) -> list[_Term]:
    managers = read_optional_rows(
        q,
        "stk_managers",
        ts_code=code,
        end_date=cutoff,
        fields="ts_code,ann_date,name,title,begin_date,end_date",
        paginate=True,
    )
    terms: dict[tuple[str, str], _Term] = {}
    for raw in managers:
        if str(raw.get("ts_code") or code) != code:
            continue
        announced, begin = parse_calendar_key(raw.get("ann_date")), parse_calendar_key(raw.get("begin_date"))
        name = str(raw.get("name") or "").strip()
        if (
            not name
            or not is_chairman_role(raw.get("title"))
            or not announced
            or announced > cutoff
            or not begin
            or begin > cutoff
        ):
            continue
        end = parse_calendar_key(raw.get("end_date"))
        # A future end date can be a planned term expiry; don't expose it as
        # an already observed resignation or use it to create a future change.
        term: _Term = {
            "name": name,
            "title": str(raw["title"]),
            "begin_date": cast(str, parse_calendar_iso(begin)),
            "ann_date": cast(str, parse_calendar_iso(announced)),
            "end_date": parse_calendar_iso(end) if end and end <= cutoff else None,
        }
        key = (name, begin)
        if key not in terms or announced > parse_calendar_key(terms[key]["ann_date"]):
            terms[key] = term
    return sorted(
        terms.values(),
        key=lambda r: (parse_calendar_key(r["begin_date"]), parse_calendar_key(r["ann_date"]), r["name"]),
    )


def enrich_governance(q: MarketQueries, code: str, historical: bool, data: Row) -> Row:
    result = deepcopy(data)
    put_observation(
        result,
        "insider",
        result.get("insider_trades_1y"),
        api="stk_holdertrade",
        inputs=["ann_date", "holder_name", "in_de", "change_vol"],
        method="native_trailing_year_holder_trade_display_alias",
    )
    cutoff = q.target.strftime("%Y%m%d")
    # Legacy disclosed-event caches are not controller cumulative ratios.
    # The dimension router derives pledge before reaching this enrichment.
    result.pop("_tushare_pledge_rows", None)
    from research_system.adapters.vendors.controller_pledge import (
        sanitize_governance_pledge,
    )

    result = sanitize_governance_pledge(result)

    ordered = _chairman_terms(q, code, cutoff)
    put_observation(
        result,
        "chairman_terms",
        ordered,
        api="stk_managers",
        inputs=["name", "title", "ann_date", "begin_date", "end_date"],
        method="visible_chairman_terms",
    )
    transitions = []
    names_by_start: dict[str, set[str]] = {}
    for term in ordered:
        names_by_start.setdefault(term["begin_date"], set()).add(term["name"])
    ambiguous_starts = sorted(day for day, names in names_by_start.items() if len(names) > 1)
    lower = (q.target - timedelta(days=365)).strftime("%Y%m%d")
    for prior, current in itertools.pairwise(ordered):
        start = parse_calendar_key(current["begin_date"])
        if (
            current["name"] != prior["name"]
            and parse_calendar_key(prior["begin_date"]) < start
            and lower <= start <= cutoff
        ):
            transitions.append(
                {
                    "from": prior["name"],
                    "to": current["name"],
                    "effective_date": current["begin_date"],
                    "ann_date": current["ann_date"],
                }
            )
    if not ambiguous_starts:
        put_observation(
            result,
            "chairman_turnover",
            transitions,
            api="stk_managers",
            inputs=["name", "title", "ann_date", "begin_date", "end_date"],
            method="distinct_chairman_succession_observed_in_trailing_365_days",
        )
    if ordered:
        result["chairman_coverage"] = {
            "start": parse_calendar_iso(lower),
            "end": q.target.isoformat(),
            "complete_history_claimed": False,
            "ambiguous_term_starts": ambiguous_starts,
            "empty_changes_mean": "no confirmed transition in returned terms; not proof of no turnover",
        }
    return result


def _quoted_targets(records: Rows, cutoff: str) -> Rows:
    by_report: dict[tuple[str, ...], Row] = {}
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
        candidate: Row = {
            "date": parse_calendar_iso(report_day),
            "broker": row.get("org_name"),
            "title": row.get("report_title"),
            "author": row.get("author_name"),
            "minimum": minimum,
            "maximum": maximum,
            "currency": "CNY",
            "basis": "report_rc quoted target bounds; not EPS × PE",
        }
        if key not in by_report:
            by_report[key] = candidate
        elif any(by_report[key][field] != candidate[field] for field in ("minimum", "maximum")):
            # Different prediction-period rows with conflicting target bounds
            # cannot silently become multiple independent broker forecasts.
            by_report[key]["conflicting_bounds"] = True
    targets = [r for r in by_report.values() if not r.get("conflicting_bounds")]
    targets.sort(key=lambda r: (cast(str, r["date"]), str(r["broker"])), reverse=True)
    return targets


def _add_implied_target(q: MarketQueries, code: str, result: Row, cutoff: str) -> None:
    target = to_positive_float(result.get("target_price_avg"))
    if target is not None:
        put_observation(
            result,
            "target_avg",
            f"¥{target}",
            api="report_rc",
            inputs=["eps", "pe", "quarter"],
            method="native_implied_target_display",
        )
        if not has_observation(result.get("upside")):
            quotes = read_optional_rows(
                q,
                "daily",
                ts_code=code,
                start_date=(q.target - timedelta(days=15)).strftime("%Y%m%d"),
                end_date=cutoff,
            )
            quotes = sorted(
                (
                    r
                    for r in quotes
                    if parse_calendar_key(r.get("trade_date")) and parse_calendar_key(r["trade_date"]) <= cutoff
                ),
                key=lambda r: parse_calendar_key(r["trade_date"]),
                reverse=True,
            )
            price = to_float(quotes[0].get("close")) if quotes else None
            if price is not None and price > 0:
                put_observation(
                    result,
                    "upside",
                    f"{(target / price - 1) * 100:+.1f}%",
                    api="report_rc+daily",
                    inputs=["report_rc.eps", "report_rc.pe", "daily.close", "daily.trade_date"],
                    method="native_implied_target_to_latest_visible_close_return",
                )
                result["upside_basis"] = {
                    "price": price,
                    "price_date": parse_calendar_iso(quotes[0]["trade_date"]),
                    "target_basis": "native EPS × PE implied target, not a broker quoted target",
                }


def _add_forecasts(result: Row, records: Rows, year: int, cutoff: str) -> None:
    for recent in cast(Rows, result.get("recent_reports", [])):
        matches = [
            row
            for row in records
            if parse_calendar_key(row.get("report_date")) == parse_calendar_key(recent.get("date"))
            and str(row.get("org_name") or "") == str(recent.get("broker") or "")
            and str(row.get("report_title") or "") == str(recent.get("title") or "")
            and (not recent.get("author") or row.get("author_name") == recent["author"])
            and parse_calendar_key(row.get("report_date")) <= cutoff
            and str(row.get("quarter")) == f"{year}Q4"
        ]
        for source in ("eps", "pe"):
            values = {v for row in matches if (v := to_float(row.get(source))) is not None}
            field = f"{source}_{year}"
            if len(values) == 1 and not has_observation(recent.get(field)):
                recent[field] = values.pop()
                cast(Provenance, result.setdefault("_field_provenance", {}))[f"recent_reports[].{field}"] = {
                    "origin": "direct",
                    "source_interface": "report_rc",
                    "source_fields": [source, "quarter", "report_date"],
                }


def enrich_research(q: MarketQueries, code: str, data: Row) -> Row:
    result = deepcopy(data)
    records = result.pop("_tushare_report_rows", None)
    cutoff = q.target.strftime("%Y%m%d")
    source: Rows = records if isinstance(records, list) else []
    targets = _quoted_targets(source, cutoff)
    put_observation(
        result,
        "broker_target_price_ranges",
        targets,
        api="report_rc",
        inputs=["report_date", "org_name", "report_title", "author_name", "min_price", "max_price"],
        method="deduplicated_quoted_target_ranges",
    )
    _add_implied_target(q, code, result, cutoff)
    _add_forecasts(result, source, q.target.year, cutoff)
    _enrich_research_documents(q, code, result)
    return result


def _report_documents(q: MarketQueries, code: str) -> Rows:
    """Use document URLs returned by research_report, never manufacture one."""
    start = (q.target - timedelta(days=365)).strftime("%Y%m%d")
    cutoff = q.target.strftime("%Y%m%d")
    rows = read_optional_rows(
        q,
        "research_report",
        ts_code=code,
        report_type="个股研报",
        start_date=start,
        end_date=cutoff,
        paginate=True,
        fields="trade_date,title,abstr,author,ts_code,inst_csname,url,report_type",
    )
    documents: Rows = []
    for row in rows:
        day = parse_calendar_key(row.get("trade_date"))
        if str(row.get("ts_code")) != code or not day or not start <= day <= cutoff:
            continue
        title, broker = str(row.get("title") or "").strip(), str(row.get("inst_csname") or "").strip()
        if not title or not broker:
            continue
        record: Row = {
            "date": parse_calendar_iso(day),
            "title": title,
            "broker": broker,
            "author": row.get("author"),
            "summary": row.get("abstr"),
            "source_interface": "research_report",
        }
        url = str(row.get("url") or "").strip()
        try:
            parsed = urlsplit(url)
            usable = parsed.scheme in {"https", "http"} and parsed.hostname and not parsed.username
        except ValueError:
            # A malformed provider URL disqualifies only the PDF, not its dated metadata.
            usable = False
        if usable:
            record["pdf"] = url
        documents.append(record)
    documents.sort(
        key=lambda row: (cast(str, row["date"]), cast(str, row["title"]), cast(str, row["broker"])), reverse=True
    )
    return list({(r["date"], r["title"], r["broker"]): r for r in documents}.values())


def _enrich_research_documents(q: MarketQueries, code: str, result: Row) -> None:
    documents = _report_documents(q, code)
    if not documents:
        return
    put_observation(
        result,
        "research_documents",
        documents,
        api="research_report",
        inputs=["trade_date", "title", "inst_csname", "url", "abstr"],
    )
    recent = cast(Rows | None, result.get("recent_reports"))
    if recent:
        for report in recent:
            matches = [d for d in documents if all(d[k] == report.get(k) for k in ("date", "title", "broker"))]
            if len(matches) == 1:
                for field in ("pdf", "summary"):
                    if not has_observation(report.get(field)) and has_observation(matches[0].get(field)):
                        report[field] = matches[0][field]
                        cast(Provenance, result.setdefault("_field_provenance", {}))[
                            f"recent_reports[].{field}"
                        ] = {
                            "origin": "direct",
                            "source_interface": "research_report",
                            "source_fields": ["url" if field == "pdf" else "abstr"],
                            "join": "exact_publication_date_title_broker",
                        }
    else:
        put_observation(
            result,
            "recent_reports",
            documents[:10],
            api="research_report",
            inputs=["trade_date", "title", "inst_csname", "url", "abstr"],
        )


def _annual_indicators(q: MarketQueries, table: Rows, cached: object) -> dict[str, dict[str, Row]]:
    by_company: dict[str, dict[str, Row]] = {}
    for item in table:
        ticker = str(item.get("symbol") or item.get("code") or "")
        if not ticker:
            continue
        rows = cached.get(ticker) if isinstance(cached, dict) else None
        if isinstance(rows, dict):
            rows = list(rows.values())
        if not isinstance(rows, list):
            rows = read_optional_rows(
                q,
                "fina_indicator",
                ts_code=ticker,
                start_date=f"{q.target.year - 7}0101",
                end_date=q.target.strftime("%Y%m%d"),
                fields="ts_code,ann_date,end_date,roe_waa,grossprofit_margin,or_yoy",
                limit=500,
            )
        annual: dict[str, Row] = {}
        for row in select_financial_rows(rows, q.target):
            period = parse_calendar_key(row.get("end_date"))
            if period.endswith("1231"):
                annual.setdefault(period, row)
        by_company[ticker] = annual
    return by_company


def _record_comparison(
    result: Row,
    own: Row,
    self_value: float,
    observations: list[tuple[Row, float]],
    peer_count: int,
    period: str,
    source: str,
    field: str,
    label: str,
    column: str,
) -> None:
    average = sum(value for _, value in observations) / len(observations)
    put_observation(
        result,
        field,
        f"{self_value - average:+.1f}pp",
        api="fina_indicator+index_member_all",
        inputs=[source, "end_date", "ann_date", "index_member_all.ts_code"],
        method="same_annual_period_self_minus_observed_peer_mean_percentage_points",
    )
    cast(Row, result.setdefault("peer_comparison_basis", {}))[field] = {
        "self": self_value,
        "peer_mean": average,
        "sample_size": len(observations),
        "selected_peer_count": peer_count,
        "financial_period": parse_calendar_iso(period),
        "unit": "percentage_points",
    }
    for item, value in [(own, self_value), *observations]:
        # A table row has one period label: do not place a different
        # year's metric under that label when only the comparison is available.
        item_period = parse_calendar_key(item.get("financial_period") or item.get("reporting_period"))
        if (not item_period or item_period == period) and not has_observation(item.get(column)):
            item[column] = value
            item["financial_period"] = parse_calendar_iso(period)
            cast(Provenance, result.setdefault("_field_provenance", {}))[f"peer_table[].{column}"] = {
                "origin": "direct",
                "source_interface": "fina_indicator",
                "source_fields": [source, "end_date", "ann_date"],
            }
    comparisons = cast(Rows, result.setdefault("peer_comparison", []))
    if not any(row.get("name") == label for row in comparisons):
        comparisons.append(
            {
                "name": label,
                "self": self_value,
                "peer": average,
                "sample_size": len(observations),
                "financial_period": parse_calendar_iso(period),
            }
        )


def enrich_peers(q: MarketQueries, code: str, data: Row) -> Row:
    """Extend same-industry peer observations without comparing mixed years."""
    result = deepcopy(data)
    raw = result.pop("_tushare_peer_rows", [])
    cached = result.pop("_tushare_peer_financials", {})
    result.pop("_tushare_peer_members", None)
    if isinstance(raw, list):
        cutoff = q.target.strftime("%Y%m%d")
        day = parse_calendar_key(result.get("valuation_date"))
        raw = [
            r
            for r in raw
            if isinstance(r, dict)
            and parse_calendar_key(r.get("trade_date"))
            and parse_calendar_key(r["trade_date"]) <= cutoff
            and (not day or parse_calendar_key(r["trade_date"]) == day)
        ]
        put_observation(
            result,
            "peers_top20_raw",
            raw[:20],
            api="index_member_all+daily_basic",
            inputs=[
                "index_member_all.ts_code",
                "daily_basic.ts_code",
                "daily_basic.total_mv",
                "daily_basic.trade_date",
            ],
            method="same_industry_members_sorted_by_same_day_market_cap_top20",
        )
    table = cast(Rows | None, result.get("peer_table"))
    if not table:
        return result
    own = next((r for r in table if r.get("is_self") or str(r.get("symbol") or r.get("code")) == code), None)
    peers = [r for r in table if r is not own]
    if own is None or not peers:
        return result
    by_company = _annual_indicators(q, table, cached)
    own_code = str(own.get("symbol") or own.get("code"))
    own_periods = by_company.get(own_code, {})
    for source, field, label, column in (
        ("roe_waa", "roe_vs", "ROE", "roe"),
        ("grossprofit_margin", "gross_margin_vs", "毛利率", "gross_margin"),
        ("or_yoy", "growth_vs", "营收同比增长", "revenue_growth"),
    ):
        for period in sorted(own_periods, reverse=True):
            self_value = to_float(own_periods[period].get(source))
            if self_value is None:
                continue
            observations = []
            for peer in peers:
                ticker = str(peer.get("symbol") or peer.get("code"))
                company = by_company.get(ticker)
                row = company.get(period) if company else None
                value = to_float(row.get(source)) if row else None
                if value is not None:
                    observations.append((peer, value))
            if not observations:
                continue
            _record_comparison(
                result, own, self_value, observations, len(peers), period, source, field, label, column
            )
            break
    return result


@lru_cache(maxsize=1)
def _native_upstream_hints() -> dict[str, str]:
    source = (
        Path(__file__).resolve().parents[3] / "domain_packs/finance_ashare/vendor/uzi_3_9_2/scripts/fetch_chain.py"
    )
    tree = ast.parse(source.read_text(encoding="utf-8"), filename=str(source))
    assignment = next(
        n
        for n in ast.walk(tree)
        if isinstance(n, ast.Assign)
        and any(isinstance(target, ast.Name) and target.id == "_UPSTREAM_HINTS" for target in n.targets)
    )
    return cast(dict[str, str], ast.literal_eval(assignment.value))


def _add_industry_hint(q: MarketQueries, code: str, industry: object, result: Row) -> None:
    if not has_observation(industry):
        members = read_optional_rows(q, "index_member_all", ts_code=code)
        members = [
            r
            for r in members
            if str(r.get("ts_code")) == code
            and parse_calendar_key(r.get("in_date"))
            and parse_calendar_key(r["in_date"]) <= q.target.strftime("%Y%m%d")
            and (
                not parse_calendar_key(r.get("out_date"))
                or parse_calendar_key(r["out_date"]) > q.target.strftime("%Y%m%d")
            )
        ]
        if members:
            member = max(members, key=lambda row: parse_calendar_key(row["in_date"]))
            industry = member.get("l3_name") or member.get("l2_name") or member.get("l1_name")
    if has_observation(industry):
        hint = next(
            (value for keyword, value in _native_upstream_hints().items() if keyword in str(industry)), None
        )
        if hint:
            put_observation(
                result,
                "industry_chain_hypothesis",
                {
                    "industry": industry,
                    "upstream_hint": hint,
                    "hypothesis": True,
                    "verified_customer_supplier_relationship": False,
                },
                api="index_member_all",
                inputs=["l3_name", "l2_name", "l1_name", "in_date", "out_date"],
                method="native_keyword_dictionary_applied_to_industry_analogy_not_native_business_field",
            )


def enrich_chain(q: MarketQueries, code: str, historical: bool, data: Row) -> Row:
    """Native business-text heuristics are hypotheses, never supplier evidence."""
    result = deepcopy(data)
    profile = result.pop("_tushare_company", None)
    industry = result.pop("_tushare_industry", None)
    if historical:
        # stock_company has no historical version/publication semantics.
        profile = {}
    elif not isinstance(profile, dict):
        profiles = read_optional_rows(
            q, "stock_company", ts_code=code, fields="ts_code,main_business,business_scope"
        )
        profile = next((r for r in profiles if str(r.get("ts_code") or code) == code), {})
    biz, scope = str(profile.get("main_business") or "").strip(), str(profile.get("business_scope") or "").strip()
    product = str(result.get("products") or "").strip()
    if not has_observation(product):
        product = ""
    if biz or scope:
        put_observation(
            result,
            "ths_zyjs",
            {"主营业务": biz, "经营范围": scope[:200]},
            api="stock_company",
            inputs=["main_business", "business_scope"],
            method="native_business_description_schema_from_tushare_not_ths_provider",
        )
    if biz:
        put_observation(
            result,
            "products",
            biz[:100],
            api="stock_company",
            inputs=["main_business"],
            method="native_business_text_fallback_for_products",
        )
        put_observation(
            result,
            "downstream",
            biz[:80],
            api="stock_company",
            inputs=["main_business"],
            method="native_business_text_downstream_hypothesis",
        )
    combined = f"{biz} {product} {scope}"
    upstream = next((value for keyword, value in _native_upstream_hints().items() if keyword in combined), None)
    if upstream is None and scope:
        upstream = f"(从经营范围推断) {scope[:80]}"
    if upstream:
        put_observation(
            result,
            "upstream",
            upstream,
            api="stock_company+fina_mainbz",
            inputs=["stock_company.main_business", "stock_company.business_scope", "fina_mainbz.bz_item"],
            method="native_upstream_keyword_hypothesis_not_verified_supplier_relationship",
        )
    sources = cast(Provenance | None, result.get("_field_provenance"))
    if sources and any(field in sources for field in ("upstream", "downstream")):
        result["chain_inference_basis"] = {
            "native_rule": "fetch_chain business/product/scope text heuristic",
            "hypothesis": True,
            "verified_customer_supplier_relationship": False,
        }
        for field in ("upstream", "downstream"):
            if field in sources:
                sources[field]["hypothesis"] = True
    if historical and not upstream:
        _add_industry_hint(q, code, industry, result)
    return result
