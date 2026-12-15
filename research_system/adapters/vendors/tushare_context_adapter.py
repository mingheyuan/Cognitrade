"""Direct and derived TuShare inputs for contextual UZI dimensions.

Only evidenced fields are emitted. Qualitative moat scores, supplier/customer
relationships and historical publication times are never inferred from a proxy.
"""
from __future__ import annotations

from datetime import timedelta
from typing import Any

from research_system.common.numbers import scaled_float, to_float
from research_system.common.timeutil import parse_date_prefix_iso


def _helpers():
    # Imported only while the router is executing, avoiding a module cycle.
    from research_system.adapters.vendors.tushare_dimension_router import (
        compact_date,
        select_visible_rows,
    )
    return compact_date, parse_date_prefix_iso, to_float, select_visible_rows


def _published(rows, target):
    compact, _, _, _ = _helpers()
    cutoff = target.strftime("%Y%m%d")
    result = []
    for row in rows:
        period = compact(row.get("end_date"))
        announced = max(compact(row.get("ann_date")), compact(row.get("f_ann_date")))
        report_type = str(row.get("report_type") or "").removesuffix(".0")
        if len(period) == 8 and period <= cutoff and len(announced) == 8 and announced <= cutoff and report_type in {"", "1", "4"}:
            result.append(row)
    return sorted(result, key=lambda row: (compact(row.get("end_date")), max(compact(row.get("ann_date")), compact(row.get("f_ann_date")))), reverse=True)


def _macro(q, historical, dependencies=None, code=None):
    compact, iso, number, visible = _helpers()
    start = q.target - timedelta(days=365)
    rates = q.rows("shibor", start_date=start.strftime("%Y%m%d"), end_date=q.target.strftime("%Y%m%d"), optional=True)
    rates = [row for row in visible(rates, q.target, "date") if compact(row.get("date")) >= start.strftime("%Y%m%d")]
    observations = []
    for row in sorted(rates, key=lambda row: compact(row.get("date"))):
        for field, label in (("on", "Shibor overnight"), ("3m", "Shibor 3 months")):
            value = number(row.get(field))
            if value is not None:
                observations.append({"date": iso(row["date"]), "metric": label, "value": value, "unit": "%", "api": "shibor", "source_url": "https://tushare.pro/document/2?doc_id=149"})
    # Monthly/quarterly interfaces expose observation periods, not as-released
    # vintages. They can enrich today's data but must not masquerade as a PIT
    # record for a historical cutoff without separate publication evidence.
    if not historical:
        for api, metric, field, doc in (
            ("cn_cpi", "CPI year-over-year", "nt_yoy", 228),
            ("cn_ppi", "PPI year-over-year", "ppi_yoy", 245),
            ("cn_m", "M2 year-over-year", "m2_yoy", 242),
            ("cn_pmi", "Manufacturing PMI", "pmi010000", 325),
        ):
            rows = q.rows(api, start_m=start.strftime("%Y%m"), end_m=q.target.strftime("%Y%m"), optional=True)
            for row in rows:
                month = str(row.get("month") or "")
                value = number(row.get(field))
                if len(month) == 6 and start.strftime("%Y%m") <= month <= q.target.strftime("%Y%m") and value is not None:
                    observations.append({"period": month, "metric": metric, "value": value, "api": api,
                                         "source_url": f"https://tushare.pro/document/2?doc_id={doc}", "vintage": "current_provider_version"})
        first_quarter = f"{start.year}Q{(start.month - 1) // 3 + 1}"
        last_quarter = f"{q.target.year}Q{(q.target.month - 1) // 3 + 1}"
        for row in q.rows("cn_gdp", start_q=first_quarter, end_q=last_quarter, optional=True):
            quarter = str(row.get("quarter") or "")
            if not (len(quarter) == 6 and quarter[4] == "Q" and quarter[5] in "1234" and first_quarter <= quarter <= last_quarter):
                continue
            for field, metric, unit in (("gdp", "GDP cumulative", "CNY_100million"), ("gdp_yoy", "GDP cumulative year-over-year", "%")):
                value = number(row.get(field))
                if value is not None:
                    observations.append({"period": quarter, "metric": metric, "value": value, "unit": unit, "api": "cn_gdp",
                                         "source_url": "https://tushare.pro/document/2?doc_id=227", "vintage": "current_provider_version"})
    data = {"observations": observations,
            "query_window": {"start": start.isoformat(), "end": q.target.isoformat()},
            "observation_scope": "dated interest rates" if historical else "dated interest rates and current-version macro series",
            "macro_inputs_requiring_publication_proof": ["GDP", "CPI", "PPI", "M2", "PMI"] if historical else []} if observations else {}
    from .tushare_text_adapter import collect_macro_evidence, extract_text_context
    context_dependencies = dependencies
    if code and not extract_text_context(dependencies).get("industry"):
        members = [r for r in _members(q, ts_code=code, historical=historical) if r.get("ts_code") == code]
        if members:
            member = max(members, key=lambda r: compact(r["in_date"]))
            industry = member.get("l3_name") or member.get("l2_name") or member.get("l1_name")
            if industry:
                context_dependencies = {**(dependencies or {}), "0_basic": {"data": {"industry": industry,
                    "classification_version": "SW2021", "industry_membership": member}}}
    evidence = collect_macro_evidence(q, context_dependencies)
    data.update(evidence)
    return data


def _similar_stocks(q, code, historical):
    from ..tushare.native_rules import native_similar_stocks

    compact, iso, number, visible = _helpers()
    memberships = [r for r in _members(q, ts_code=code, historical=historical) if r.get("ts_code") == code]
    if not memberships:
        return {}
    membership = max(memberships, key=lambda r: compact(r["in_date"]))
    industry = membership.get("l3_name") or membership.get("l2_name") or membership.get("l1_name")
    if not industry:
        return {}
    cutoff = q.target.strftime("%Y%m%d")
    cache = {}
    name_proven = set()

    def basic(ti):
        if ti.full in cache:
            return cache[ti.full]
        rows = visible(q.rows("daily_basic", ts_code=ti.full, start_date=(q.target - timedelta(days=15)).strftime("%Y%m%d"), end_date=cutoff, optional=True), q.target, "trade_date")
        rows = [r for r in rows if str(r.get("ts_code") or ti.full) == ti.full]
        row = max(rows, key=lambda r: compact(r["trade_date"])) if rows else {}
        result = {"industry": industry, "price": number(row.get("close")), "pe_ttm": number(row.get("pe_ttm")),
                  "pb": number(row.get("pb")), "observed_date": iso(row.get("trade_date"))}
        mcap = number(row.get("total_mv"))
        if mcap is not None:
            result["market_cap"] = f"{round(mcap / 10000, 1)}亿"
        if ti.full != code and result.get("price"):
            quotes = q.rows("daily", ts_code=ti.full, trade_date=row["trade_date"], optional=True)
            quote = next((r for r in quotes if str(r.get("ts_code") or ti.full) == ti.full and compact(r.get("trade_date")) == compact(row["trade_date"])), {})
            result["change_pct"] = number(quote.get("pct_chg"))
            if historical:
                names = q.rows("namechange", ts_code=ti.full, optional=True)
                names = [r for r in names if compact(r.get("ann_date")) and compact(r["ann_date"]) <= cutoff
                         and compact(r.get("start_date")) and compact(r["start_date"]) <= cutoff
                         and (not compact(r.get("end_date")) or compact(r["end_date"]) >= cutoff)]
                latest = max(names, key=lambda r: compact(r["start_date"])) if names else {}
            else:
                names = q.rows("stock_basic", ts_code=ti.full, fields="ts_code,name", optional=True)
                latest = next((r for r in names if str(r.get("ts_code") or ti.full) == ti.full), {})
            if latest.get("name"):
                result["name"] = latest["name"]
                name_proven.add(ti.full)
            else:
                # Prevent the native static list's present-day known_name from
                # masquerading as the company's historically observed name.
                result["name"] = ti.full
        cache[ti.full] = result
        return result

    data = native_similar_stocks(code, basic)
    for row in data.get("similar_stocks", []):
        row["observed_date"] = cache.get(row["code"], {}).get("observed_date")
        if row["code"] not in name_proven:
            row.pop("name", None)
        row["similarity_basis"] = "native UZI static industry peers and PE-proximity heuristic, clipped to 75–98%; defaults to 85 without PE"
    data["selection_basis"] = "pinned native INDUSTRY_PEERS/INDUSTRY_ALIASES matching order; not a measured similarity model"
    data["_field_provenance"] = {"similar_stocks": {"origin": "derived", "source_interface": "index_member_all+daily_basic+daily+namechange",
        "source_fields": ["l3_name", "close", "pe_ttm", "total_mv", "pct_chg", "name"],
        "method": "pinned native fetch_similar_stocks.main and _fetch_peer_basics on visible endpoint observations", "hypothesis": True},
        "peers_attempted": {"origin": "derived", "method": "native candidate-list length, not successful API calls", "source_fields": ["native.INDUSTRY_PEERS"]}}
    return data


def _members(q, *, historical, **params):
    compact, _, _, _ = _helpers()
    rows = q.rows("index_member_all", is_new="Y", optional=True, **params)
    if historical:
        rows += q.rows("index_member_all", is_new="N", optional=True, **params)
    cutoff = q.target.strftime("%Y%m%d")
    rows = [row for row in rows if len(compact(row.get("in_date"))) == 8
            and compact(row.get("in_date")) <= cutoff
            and (not row.get("out_date") or compact(row["out_date"]) > cutoff)]
    return list({(row.get("ts_code"), row.get("l3_code"), row.get("in_date")): row for row in rows}.values())


def _peers(dimension, q, code, historical):
    compact, iso, number, visible = _helpers()
    memberships = [row for row in _members(q, ts_code=code, historical=historical) if str(row.get("ts_code")) == code]
    if not memberships:
        return {}
    membership = max(memberships, key=lambda row: compact(row["in_date"]))
    industry_code = membership.get("l3_code")
    if not industry_code:
        return {}
    data = {"classification_version": "SW2021", "industry": membership.get("l3_name"), "industry_code": industry_code}
    members = _members(q, l3_code=industry_code, historical=historical)
    names = {str(row.get("ts_code")): row.get("name") for row in members}
    target_quotes = visible(q.rows("daily_basic", ts_code=code,
                                   start_date=(q.target - timedelta(days=15)).strftime("%Y%m%d"),
                                   end_date=q.target.strftime("%Y%m%d"), optional=True), q.target, "trade_date")
    if not target_quotes:
        return data
    target_quote = max(target_quotes, key=lambda row: compact(row["trade_date"]))
    trade_date = compact(target_quote["trade_date"])
    market = q.rows("daily_basic", trade_date=trade_date,
                    fields="ts_code,trade_date,close,pe_ttm,pb,total_mv", paginate=True, optional=True)
    same_day = {str(row.get("ts_code")): row for row in market if compact(row.get("trade_date")) == trade_date and str(row.get("ts_code")) in names}
    same_day[code] = target_quote

    def normalized(row):
        ticker = str(row["ts_code"])
        return {"symbol": ticker, "code": ticker, "name": names.get(ticker) or ticker,
                "price": number(row.get("close")), "pe": number(row.get("pe_ttm")), "pe_basis": "TTM",
                "pb": number(row.get("pb")), "market_cap": scaled_float(row.get("total_mv"), 10000),
                "observed_at": iso(row["trade_date"]), "currency": "CNY", "is_self": ticker == code}

    ranked = sorted((normalized(row) for row in same_day.values() if number(row.get("total_mv")) is not None), key=lambda row: (-row["market_cap"], row["symbol"]))
    target = normalized(target_quote)
    peers = [row for row in ranked if row["symbol"] != code][:4 if dimension == "similar_stocks" else 5]
    if historical:
        cutoff = q.target.strftime("%Y%m%d")
        for item in [target, *peers]:
            ticker = item["symbol"]
            versions = q.rows("namechange", ts_code=ticker, optional=True)
            versions = [r for r in versions if str(r.get("ts_code") or ticker) == ticker
                        and compact(r.get("ann_date")) and compact(r["ann_date"]) <= cutoff
                        and compact(r.get("start_date")) and compact(r["start_date"]) <= cutoff
                        and (not compact(r.get("end_date")) or compact(r["end_date"]) >= cutoff)]
            version = max(versions, key=lambda r: (compact(r["start_date"]), compact(r["ann_date"]))) if versions else {}
            item.pop("name", None)
            if version.get("name"):
                item["name"] = version["name"]
                item["name_basis"] = "cutoff_visible_namechange"
            else:
                item["name_gap"] = "historical_name_not_proven"
        data.setdefault("_field_provenance", {})["peer_table[].name"] = {
            "origin": "direct", "source_interface": "namechange", "source_fields": ["name", "ann_date", "start_date", "end_date"]}
    data.update(target=target, self=target,
                selection_basis="same SW2021 level-3 industry, descending same-day market capitalization; excludes target",
                valuation_date=iso(trade_date))
    if dimension == "similar_stocks":
        if peers:
            data.update(stocks=peers, similar_stocks=peers)
        return data
    # Finance comparisons must use one common announced annual period.
    by_company = {}
    financial_rows = {}
    for item in [target, *peers]:
        rows = _published(q.rows("fina_indicator", ts_code=item["symbol"],
                                 start_date=f"{q.target.year - 7}0101",
                                 end_date=q.target.strftime("%Y%m%d"), limit=500,
                                 optional=True), q.target)
        annual = {}
        for row in rows:
            period = compact(row.get("end_date"))
            if period.endswith("1231"):
                annual.setdefault(period, row)
        by_company[item["symbol"]] = annual
        financial_rows[item["symbol"]] = rows
    common = set.intersection(*(set(rows) for rows in by_company.values())) if by_company else set()
    period = max(common) if common else None
    if period:
        for item in [target, *peers]:
            indicator = by_company[item["symbol"]][period]
            item.update(roe=number(indicator.get("roe_waa")), revenue_growth=number(indicator.get("or_yoy")), financial_period=iso(period), reporting_period=iso(period))
    if peers:
        data.update(peers=peers, peer_table=[target, *peers])
        comparisons = []
        for field, label in (("pe", "PE-TTM"), ("pb", "PB"), ("roe", "ROE")):
            values = [row[field] for row in peers if row.get(field) is not None]
            if target.get(field) is not None and values:
                comparisons.append({"name": label, "self": target[field], "peer": sum(values) / len(values),
                                    "sample_size": len(values), "financial_period": iso(period) if field == "roe" and period else None})
        data["peer_comparison"] = comparisons
        data["rank"] = f"行业市值第 {next((i + 1 for i, row in enumerate(ranked) if row['symbol'] == code), 1)} / {len(ranked)}（有同日行情的成分）"
    from .tushare_numeric_enrichment import enrich_peers
    data.update(_tushare_peer_rows=sorted(same_day.values(), key=lambda r: -(number(r.get("total_mv")) or 0))[:20],
                _tushare_peer_financials=financial_rows, _tushare_peer_members=members)
    return enrich_peers(q, code, data)


def _chain(q, code, historical):
    compact, iso, number, _ = _helpers()
    rows = q.rows("fina_mainbz", ts_code=code, type="P", end_date=q.target.strftime("%Y%m%d"), paginate=True, optional=True)
    cutoff = q.target.strftime("%Y%m%d")
    rows = [row for row in rows if row.get("bz_item") and len(compact(row.get("end_date"))) == 8 and compact(row["end_date"]) <= cutoff]
    if historical:
        # The segment API has no publication date. A statement from that period
        # only proves the period was disclosed, not when this segment version
        # appeared. Use only rows with explicit publication evidence supplied
        # by the endpoint; otherwise keep these fields for native fallback.
        original_count = len(rows)
        rows = _published(rows, q.target)
        if original_count > len(rows):
            q.queries.append({"api": "fina_mainbz", "status": "historical_visibility_unproven",
                              "raw_row_count": original_count, "retained_row_count": len(rows),
                              "reason": "missing_or_post_cutoff_publication_evidence",
                              "publication_cutoff": q.target.isoformat()})
    if not rows:
        return {}
    period = max(compact(row["end_date"]) for row in rows)
    rows = [row for row in rows if compact(row["end_date"]) == period]
    segments = []
    for row in rows:
        revenue = number(row.get("bz_sales"))
        if revenue is None or revenue < 0 or str(row.get("bz_item")) in {"合计", "总计"}:
            continue
        segments.append({"name": str(row["bz_item"]), "revenue": revenue, "profit": number(row.get("bz_profit")),
                         "cost": number(row.get("bz_cost")), "currency": row.get("curr_type") or "CNY", "period": iso(period)})
    if not segments:
        return {}
    currencies = {row["currency"] for row in segments}
    breakdown = [{"name": row["name"], "value": row["revenue"] / 1e8} for row in segments] if currencies == {"CNY"} else []
    return {"segments": segments, "main_business_breakdown": breakdown, "main_business_raw": rows,
            "products": "、".join(row["name"] for row in segments),
            "business_breakdown_unit": "CNY_100million" if breakdown else "mixed_currencies_not_aggregated",
            "business_period": iso(period)}


def _moat(q, code):
    compact, iso, number, _ = _helpers()
    rows = _published(q.rows("income", ts_code=code, start_date=f"{q.target.year - 2}0101",
                            end_date=q.target.strftime("%Y%m%d"), limit=100, optional=True,
                            fields="ts_code,ann_date,f_ann_date,end_date,report_type,rd_exp,revenue,total_revenue"), q.target)
    rows = [row for row in rows if str(row.get("ts_code") or code) == code and number(row.get("rd_exp")) is not None]
    if not rows:
        return {}
    row = rows[0]
    expense = number(row.get("rd_exp"))
    revenue = number(row.get("revenue"))
    revenue_field = "income.revenue"
    if revenue is None:
        revenue = number(row.get("total_revenue"))
        revenue_field = "income.total_revenue"
    ratio = expense / revenue * 100 if revenue is not None and revenue > 0 else None
    announced = max(compact(row.get("ann_date")), compact(row.get("f_ann_date")))
    rd = {"metric": "research_and_development_expense", "expense": expense, "currency": "CNY",
          "period": iso(row["end_date"]), "ann_date": iso(announced), "revenue": revenue,
          "expense_to_revenue_pct": ratio, "source_fields": ["income.rd_exp", revenue_field]}
    summary = f"{iso(row['end_date'])} 研发费用 {expense / 1e8:.2f} 亿元"
    if ratio is not None:
        summary += f"，占同期营业收入 {ratio:.2f}%"
    return {"research_and_development": rd, "rd_summary": summary,
            "rd_metric_basis": "reported expense, not total R&D investment or a moat score"}


def collect_context_dimension(dimension: str, q, code: str, dependencies: dict | None = None, historical: bool = False) -> dict[str, Any]:
    if dimension == "3_macro":
        return _macro(q, historical, dependencies, code=code)
    if dimension == "similar_stocks":
        return _similar_stocks(q, code, historical)
    if dimension == "4_peers":
        return _peers(dimension, q, code, historical)
    if dimension == "5_chain":
        from .tushare_numeric_enrichment import enrich_chain
        return enrich_chain(q, code, historical, _chain(q, code, historical))
    if dimension == "14_moat":
        return _moat(q, code)
    return {}
