"""Direct and derived TuShare inputs for contextual UZI dimensions.

Only evidenced fields are emitted. Qualitative moat scores, supplier/customer
relationships and historical publication times are never inferred from a proxy.
"""

from __future__ import annotations

from collections.abc import Mapping
from datetime import date, timedelta
from types import SimpleNamespace
from typing import Protocol, TypedDict, cast

from research_system.adapters.tushare.native_rules import native_similar_stocks
from research_system.adapters.tushare.numeric import Row
from research_system.adapters.tushare.queries import Rows
from research_system.adapters.tushare.research import enrich_chain, enrich_peers
from research_system.adapters.tushare.text import (
    TextQueries,
    collect_macro_evidence,
    extract_text_context,
)
from research_system.adapters.vendors.tushare_dimension_router import (
    select_visible_rows,
)
from research_system.common.numbers import scaled_float, to_float
from research_system.common.timeutil import parse_date_prefix, parse_date_prefix_iso


class ContextQueries(TextQueries, Protocol):
    queries: Rows


class _Segment(TypedDict):
    name: str
    revenue: float
    profit: float | None
    cost: float | None
    currency: object
    period: str


def _published(rows: Rows, target: date) -> Rows:
    # This feed compares reported eight-character periods, independent of calendar conversion.
    cutoff = target.strftime("%Y%m%d")
    visible: list[tuple[str, str, Row]] = []
    for row in rows:
        period = parse_date_prefix(row.get("end_date"))
        announced = max(parse_date_prefix(row.get("ann_date")), parse_date_prefix(row.get("f_ann_date")))
        report_type = str(row.get("report_type") or "").removesuffix(".0")
        if (
            len(period) == 8
            and period <= cutoff
            and len(announced) == 8
            and announced <= cutoff
            and report_type in {"", "1", "4"}
        ):
            visible.append((period, announced, row))
    visible.sort(key=lambda item: (item[0], item[1]), reverse=True)
    return [row for _, _, row in visible]


def _current_series(q: ContextQueries, start: date, observations: Rows) -> None:
    for api, metric, field, doc in (
        ("cn_cpi", "CPI year-over-year", "nt_yoy", 228),
        ("cn_ppi", "PPI year-over-year", "ppi_yoy", 245),
        ("cn_m", "M2 year-over-year", "m2_yoy", 242),
        ("cn_pmi", "Manufacturing PMI", "pmi010000", 325),
    ):
        rows = q.rows(api, start_m=start.strftime("%Y%m"), end_m=q.target.strftime("%Y%m"), optional=True)
        for row in rows:
            month = str(row.get("month") or "")
            value = to_float(row.get(field))
            if (
                len(month) == 6
                and start.strftime("%Y%m") <= month <= q.target.strftime("%Y%m")
                and value is not None
            ):
                observations.append(
                    {
                        "period": month,
                        "metric": metric,
                        "value": value,
                        "api": api,
                        "source_url": f"https://tushare.pro/document/2?doc_id={doc}",
                        "vintage": "current_provider_version",
                    }
                )
    first_quarter = f"{start.year}Q{(start.month - 1) // 3 + 1}"
    last_quarter = f"{q.target.year}Q{(q.target.month - 1) // 3 + 1}"
    for row in q.rows("cn_gdp", start_q=first_quarter, end_q=last_quarter, optional=True):
        quarter = str(row.get("quarter") or "")
        if not (
            len(quarter) == 6
            and quarter[4] == "Q"
            and quarter[5] in "1234"
            and first_quarter <= quarter <= last_quarter
        ):
            continue
        for field, metric, unit in (
            ("gdp", "GDP cumulative", "CNY_100million"),
            ("gdp_yoy", "GDP cumulative year-over-year", "%"),
        ):
            value = to_float(row.get(field))
            if value is not None:
                observations.append(
                    {
                        "period": quarter,
                        "metric": metric,
                        "value": value,
                        "unit": unit,
                        "api": "cn_gdp",
                        "source_url": "https://tushare.pro/document/2?doc_id=227",
                        "vintage": "current_provider_version",
                    }
                )


def _macro(q: ContextQueries, historical: bool, dependencies: Mapping[str, object] | None, code: str) -> Row:
    start = q.target - timedelta(days=365)
    rates = q.rows(
        "shibor", start_date=start.strftime("%Y%m%d"), end_date=q.target.strftime("%Y%m%d"), optional=True
    )
    rates = [
        row
        for row in select_visible_rows(rates, q.target, "date")
        if parse_date_prefix(row.get("date")) >= start.strftime("%Y%m%d")
    ]
    observations: Rows = []
    for row in sorted(rates, key=lambda row: parse_date_prefix(row.get("date"))):
        for field, label in (("on", "Shibor overnight"), ("3m", "Shibor 3 months")):
            value = to_float(row.get(field))
            if value is not None:
                observations.append(
                    {
                        "date": parse_date_prefix_iso(row["date"]),
                        "metric": label,
                        "value": value,
                        "unit": "%",
                        "api": "shibor",
                        "source_url": "https://tushare.pro/document/2?doc_id=149",
                    }
                )
    # Monthly/quarterly interfaces expose observation periods, not as-released
    # vintages. They can enrich today's data but must not masquerade as a PIT
    # record for a historical cutoff without separate publication evidence.
    if not historical:
        _current_series(q, start, observations)
    data: Row = (
        {
            "observations": observations,
            "query_window": {"start": start.isoformat(), "end": q.target.isoformat()},
            "observation_scope": "dated interest rates"
            if historical
            else "dated interest rates and current-version macro series",
            "macro_inputs_requiring_publication_proof": ["GDP", "CPI", "PPI", "M2", "PMI"]
            if historical
            else [],
        }
        if observations
        else {}
    )
    context_dependencies = dependencies
    if code and not extract_text_context(dependencies).get("industry"):
        members = [r for r in _members(q, ts_code=code, historical=historical) if r.get("ts_code") == code]
        if members:
            member = max(members, key=lambda r: parse_date_prefix(r["in_date"]))
            industry = member.get("l3_name") or member.get("l2_name") or member.get("l1_name")
            if industry:
                merged = dict(dependencies) if dependencies is not None else {}
                merged["0_basic"] = {
                    "data": {
                        "industry": industry,
                        "classification_version": "SW2021",
                        "industry_membership": member,
                    }
                }
                context_dependencies = merged
    evidence = collect_macro_evidence(q, context_dependencies)
    data.update(evidence)
    return data


def _similar_name(q: ContextQueries, ticker: str, historical: bool, cutoff: str) -> object:
    if historical:
        names = q.rows("namechange", ts_code=ticker, optional=True)
        names = [
            r
            for r in names
            if parse_date_prefix(r.get("ann_date"))
            and parse_date_prefix(r["ann_date"]) <= cutoff
            and parse_date_prefix(r.get("start_date"))
            and parse_date_prefix(r["start_date"]) <= cutoff
            and (not parse_date_prefix(r.get("end_date")) or parse_date_prefix(r["end_date"]) >= cutoff)
        ]
        latest = max(names, key=lambda r: parse_date_prefix(r["start_date"])) if names else {}
    else:
        names = q.rows("stock_basic", ts_code=ticker, fields="ts_code,name", optional=True)
        latest = next((r for r in names if str(r.get("ts_code") or ticker) == ticker), {})
    return latest.get("name")


def _similar_stocks(q: ContextQueries, code: str, historical: bool) -> Row:
    memberships = [r for r in _members(q, ts_code=code, historical=historical) if r.get("ts_code") == code]
    if not memberships:
        return {}
    membership = max(memberships, key=lambda r: parse_date_prefix(r["in_date"]))
    industry = membership.get("l3_name") or membership.get("l2_name") or membership.get("l1_name")
    if not industry:
        return {}
    cutoff = q.target.strftime("%Y%m%d")
    cache: dict[str, Row] = {}
    name_proven = set()

    def basic(ti: SimpleNamespace) -> Row:
        ticker = cast(str, ti.full)
        if ticker in cache:
            return cache[ticker]
        rows = select_visible_rows(
            q.rows(
                "daily_basic",
                ts_code=ticker,
                start_date=(q.target - timedelta(days=15)).strftime("%Y%m%d"),
                end_date=cutoff,
                optional=True,
            ),
            q.target,
            "trade_date",
        )
        rows = [r for r in rows if str(r.get("ts_code") or ticker) == ticker]
        row = max(rows, key=lambda r: parse_date_prefix(r["trade_date"])) if rows else {}
        result: Row = {
            "industry": industry,
            "price": to_float(row.get("close")),
            "pe_ttm": to_float(row.get("pe_ttm")),
            "pb": to_float(row.get("pb")),
            "observed_date": parse_date_prefix_iso(row.get("trade_date")),
        }
        mcap = to_float(row.get("total_mv"))
        if mcap is not None:
            result["market_cap"] = f"{round(mcap / 10000, 1)}亿"
        if ticker != code and result.get("price"):
            quotes = q.rows("daily", ts_code=ticker, trade_date=row["trade_date"], optional=True)
            quote = next(
                (
                    r
                    for r in quotes
                    if str(r.get("ts_code") or ticker) == ticker
                    and parse_date_prefix(r.get("trade_date")) == parse_date_prefix(row["trade_date"])
                ),
                {},
            )
            result["change_pct"] = to_float(quote.get("pct_chg"))
            name = _similar_name(q, ticker, historical, cutoff)
            if name:
                result["name"] = name
                name_proven.add(ticker)
            else:
                # Prevent the native static list's present-day known_name from
                # masquerading as the company's historically observed name.
                result["name"] = ticker
        cache[ticker] = result
        return result

    data = native_similar_stocks(code, basic)
    _add_similarity_evidence(data, cache, name_proven)
    return data


def _add_similarity_evidence(data: Row, cache: dict[str, Row], name_proven: set[str]) -> None:
    for row in cast(Rows, data.get("similar_stocks", [])):
        observation = cache.get(cast(str, row["code"]))
        row["observed_date"] = observation.get("observed_date") if observation else None
        if row["code"] not in name_proven:
            row.pop("name", None)
        row["similarity_basis"] = (
            "native UZI static industry peers and PE-proximity heuristic, clipped to 75–98%; defaults to 85 without PE"
        )
    data["selection_basis"] = (
        "pinned native INDUSTRY_PEERS/INDUSTRY_ALIASES matching order; not a measured similarity model"
    )
    data["_field_provenance"] = {
        "similar_stocks": {
            "origin": "derived",
            "source_interface": "index_member_all+daily_basic+daily+namechange",
            "source_fields": ["l3_name", "close", "pe_ttm", "total_mv", "pct_chg", "name"],
            "method": "pinned native fetch_similar_stocks.main and _fetch_peer_basics on visible endpoint observations",
            "hypothesis": True,
        },
        "peers_attempted": {
            "origin": "derived",
            "method": "native candidate-list length, not successful API calls",
            "source_fields": ["native.INDUSTRY_PEERS"],
        },
    }


def _members(q: ContextQueries, *, historical: bool, **params: object) -> Rows:
    rows = q.rows("index_member_all", is_new="Y", optional=True, **params)
    if historical:
        rows += q.rows("index_member_all", is_new="N", optional=True, **params)
    cutoff = q.target.strftime("%Y%m%d")
    rows = [
        row
        for row in rows
        if len(parse_date_prefix(row.get("in_date"))) == 8
        and parse_date_prefix(row.get("in_date")) <= cutoff
        and (not row.get("out_date") or parse_date_prefix(row["out_date"]) > cutoff)
    ]
    return list({(row.get("ts_code"), row.get("l3_code"), row.get("in_date")): row for row in rows}.values())


def _price_row(row: Row, code: str, names: dict[str, object]) -> Row:
    ticker = str(row["ts_code"])
    return {
        "symbol": ticker,
        "code": ticker,
        "name": names.get(ticker) or ticker,
        "price": to_float(row.get("close")),
        "pe": to_float(row.get("pe_ttm")),
        "pe_basis": "TTM",
        "pb": to_float(row.get("pb")),
        "market_cap": scaled_float(row.get("total_mv"), 10000),
        "observed_at": parse_date_prefix_iso(row["trade_date"]),
        "currency": "CNY",
        "is_self": ticker == code,
    }


def _historical_names(q: ContextQueries, items: Rows, data: Row) -> None:
    cutoff = q.target.strftime("%Y%m%d")
    for item in items:
        ticker = item["symbol"]
        versions = q.rows("namechange", ts_code=ticker, optional=True)
        versions = [
            r
            for r in versions
            if str(r.get("ts_code") or ticker) == ticker
            and parse_date_prefix(r.get("ann_date"))
            and parse_date_prefix(r["ann_date"]) <= cutoff
            and parse_date_prefix(r.get("start_date"))
            and parse_date_prefix(r["start_date"]) <= cutoff
            and (not parse_date_prefix(r.get("end_date")) or parse_date_prefix(r["end_date"]) >= cutoff)
        ]
        version = (
            max(versions, key=lambda r: (parse_date_prefix(r["start_date"]), parse_date_prefix(r["ann_date"])))
            if versions
            else {}
        )
        item.pop("name", None)
        if version.get("name"):
            item["name"] = version["name"]
            item["name_basis"] = "cutoff_visible_namechange"
        else:
            item["name_gap"] = "historical_name_not_proven"
    data["_field_provenance"] = {
        "peer_table[].name": {
            "origin": "direct",
            "source_interface": "namechange",
            "source_fields": ["name", "ann_date", "start_date", "end_date"],
        }
    }


def _annual_peer_metrics(q: ContextQueries, items: Rows) -> tuple[dict[str, Rows], str | None]:
    # Finance comparisons must use one common announced annual period.
    by_company: dict[str, dict[str, Row]] = {}
    financial_rows: dict[str, Rows] = {}
    for item in items:
        ticker = cast(str, item["symbol"])
        rows = _published(
            q.rows(
                "fina_indicator",
                ts_code=item["symbol"],
                start_date=f"{q.target.year - 7}0101",
                end_date=q.target.strftime("%Y%m%d"),
                limit=500,
                optional=True,
            ),
            q.target,
        )
        annual: dict[str, Row] = {}
        for row in rows:
            period = parse_date_prefix(row.get("end_date"))
            if period.endswith("1231"):
                annual.setdefault(period, row)
        by_company[ticker] = annual
        financial_rows[ticker] = rows
    common = set.intersection(*(set(rows) for rows in by_company.values()))
    common_period = max(common) if common else None
    if common_period:
        for item in items:
            indicator = by_company[cast(str, item["symbol"])][common_period]
            item.update(
                roe=to_float(indicator.get("roe_waa")),
                revenue_growth=to_float(indicator.get("or_yoy")),
                financial_period=parse_date_prefix_iso(common_period),
                reporting_period=parse_date_prefix_iso(common_period),
            )
    return financial_rows, common_period


def _compare_peers(data: Row, code: str, target: Row, peers: Rows, ranked: Rows, period: str | None) -> None:
    data.update(peers=peers, peer_table=[target, *peers])
    comparisons = []
    for field, label in (("pe", "PE-TTM"), ("pb", "PB"), ("roe", "ROE")):
        values = [cast(float, row[field]) for row in peers if row.get(field) is not None]
        if target.get(field) is not None and values:
            comparisons.append(
                {
                    "name": label,
                    "self": target[field],
                    "peer": sum(values) / len(values),
                    "sample_size": len(values),
                    "financial_period": parse_date_prefix_iso(period) if field == "roe" and period else None,
                }
            )
    data["peer_comparison"] = comparisons
    data["rank"] = (
        f"行业市值第 {next((i + 1 for i, row in enumerate(ranked) if row['symbol'] == code), 1)} / {len(ranked)}（有同日行情的成分）"
    )


def _peers(q: ContextQueries, code: str, historical: bool) -> Row:
    memberships = [
        row for row in _members(q, ts_code=code, historical=historical) if str(row.get("ts_code")) == code
    ]
    if not memberships:
        return {}
    membership = max(memberships, key=lambda row: parse_date_prefix(row["in_date"]))
    industry_code = membership.get("l3_code")
    if not industry_code:
        return {}
    data: Row = {
        "classification_version": "SW2021",
        "industry": membership.get("l3_name"),
        "industry_code": industry_code,
    }
    members = _members(q, l3_code=industry_code, historical=historical)
    names = {str(row.get("ts_code")): row.get("name") for row in members}
    target_quotes = select_visible_rows(
        q.rows(
            "daily_basic",
            ts_code=code,
            start_date=(q.target - timedelta(days=15)).strftime("%Y%m%d"),
            end_date=q.target.strftime("%Y%m%d"),
            optional=True,
        ),
        q.target,
        "trade_date",
    )
    if not target_quotes:
        return data
    target_quote = max(target_quotes, key=lambda row: parse_date_prefix(row["trade_date"]))
    trade_date = parse_date_prefix(target_quote["trade_date"])
    market = q.rows(
        "daily_basic",
        trade_date=trade_date,
        fields="ts_code,trade_date,close,pe_ttm,pb,total_mv",
        paginate=True,
        optional=True,
    )
    same_day = {
        str(row.get("ts_code")): row
        for row in market
        if parse_date_prefix(row.get("trade_date")) == trade_date and str(row.get("ts_code")) in names
    }
    same_day[code] = target_quote

    ranked = sorted(
        (
            _price_row(row, code, names)
            for row in same_day.values()
            if to_float(row.get("total_mv")) is not None
        ),
        key=lambda row: (-cast(float, row["market_cap"]), cast(str, row["symbol"])),
    )
    target = _price_row(target_quote, code, names)
    peers = [row for row in ranked if row["symbol"] != code][:5]
    items = [target, *peers]
    if historical:
        _historical_names(q, items, data)
    data.update(
        target=target,
        self=target,
        selection_basis="same SW2021 level-3 industry, descending same-day market capitalization; excludes target",
        valuation_date=parse_date_prefix_iso(trade_date),
    )
    financial_rows, period = _annual_peer_metrics(q, items)
    if peers:
        _compare_peers(data, code, target, peers, ranked, period)
    data.update(
        _tushare_peer_rows=sorted(same_day.values(), key=lambda r: -(to_float(r.get("total_mv")) or 0))[:20],
        _tushare_peer_financials=financial_rows,
        _tushare_peer_members=members,
    )
    return enrich_peers(q, code, data)


def _chain(q: ContextQueries, code: str, historical: bool) -> Row:
    rows = q.rows(
        "fina_mainbz",
        ts_code=code,
        type="P",
        end_date=q.target.strftime("%Y%m%d"),
        paginate=True,
        optional=True,
    )
    cutoff = q.target.strftime("%Y%m%d")
    rows = [
        row
        for row in rows
        if row.get("bz_item")
        and len(parse_date_prefix(row.get("end_date"))) == 8
        and parse_date_prefix(row["end_date"]) <= cutoff
    ]
    if historical:
        # The segment API has no publication date. A statement from that period
        # only proves the period was disclosed, not when this segment version
        # appeared. Use only rows with explicit publication evidence supplied
        # by the endpoint; otherwise keep these fields for native fallback.
        original_count = len(rows)
        rows = _published(rows, q.target)
        if original_count > len(rows):
            q.queries.append(
                {
                    "api": "fina_mainbz",
                    "status": "historical_visibility_unproven",
                    "raw_row_count": original_count,
                    "retained_row_count": len(rows),
                    "reason": "missing_or_post_cutoff_publication_evidence",
                    "publication_cutoff": q.target.isoformat(),
                }
            )
    if not rows:
        return {}
    period = max(parse_date_prefix(row["end_date"]) for row in rows)
    rows = [row for row in rows if parse_date_prefix(row["end_date"]) == period]
    segments: list[_Segment] = []
    for row in rows:
        revenue = to_float(row.get("bz_sales"))
        if revenue is None or revenue < 0 or str(row.get("bz_item")) in {"合计", "总计"}:
            continue
        segments.append(
            {
                "name": str(row["bz_item"]),
                "revenue": revenue,
                "profit": to_float(row.get("bz_profit")),
                "cost": to_float(row.get("bz_cost")),
                "currency": row.get("curr_type") or "CNY",
                "period": parse_date_prefix_iso(period),
            }
        )
    if not segments:
        return {}
    currencies = {row["currency"] for row in segments}
    breakdown = (
        [{"name": row["name"], "value": row["revenue"] / 1e8} for row in segments]
        if currencies == {"CNY"}
        else []
    )
    return {
        "segments": segments,
        "main_business_breakdown": breakdown,
        "main_business_raw": rows,
        "products": "、".join(row["name"] for row in segments),
        "business_breakdown_unit": "CNY_100million" if breakdown else "mixed_currencies_not_aggregated",
        "business_period": parse_date_prefix_iso(period),
    }


def _moat(q: ContextQueries, code: str) -> Row:
    rows = _published(
        q.rows(
            "income",
            ts_code=code,
            start_date=f"{q.target.year - 2}0101",
            end_date=q.target.strftime("%Y%m%d"),
            limit=100,
            optional=True,
            fields="ts_code,ann_date,f_ann_date,end_date,report_type,rd_exp,revenue,total_revenue",
        ),
        q.target,
    )
    for row in rows:
        if str(row.get("ts_code") or code) == code and (expense := to_float(row.get("rd_exp"))) is not None:
            break
    else:
        return {}
    revenue = to_float(row.get("revenue"))
    revenue_field = "income.revenue"
    if revenue is None:
        revenue = to_float(row.get("total_revenue"))
        revenue_field = "income.total_revenue"
    ratio = expense / revenue * 100 if revenue is not None and revenue > 0 else None
    announced = max(parse_date_prefix(row.get("ann_date")), parse_date_prefix(row.get("f_ann_date")))
    rd = {
        "metric": "research_and_development_expense",
        "expense": expense,
        "currency": "CNY",
        "period": parse_date_prefix_iso(row["end_date"]),
        "ann_date": parse_date_prefix_iso(announced),
        "revenue": revenue,
        "expense_to_revenue_pct": ratio,
        "source_fields": ["income.rd_exp", revenue_field],
    }
    summary = f"{parse_date_prefix_iso(row['end_date'])} 研发费用 {expense / 1e8:.2f} 亿元"
    if ratio is not None:
        summary += f"，占同期营业收入 {ratio:.2f}%"
    return {
        "research_and_development": rd,
        "rd_summary": summary,
        "rd_metric_basis": "reported expense, not total R&D investment or a moat score",
    }


def collect_context_dimension(
    dimension: str,
    q: ContextQueries,
    code: str,
    dependencies: Mapping[str, object] | None = None,
    historical: bool = False,
) -> Row:
    if dimension == "3_macro":
        return _macro(q, historical, dependencies, code=code)
    if dimension == "similar_stocks":
        return _similar_stocks(q, code, historical)
    if dimension == "4_peers":
        return _peers(q, code, historical)
    if dimension == "5_chain":
        return enrich_chain(q, code, historical, _chain(q, code, historical))
    if dimension == "14_moat":
        return _moat(q, code)
    return {}
