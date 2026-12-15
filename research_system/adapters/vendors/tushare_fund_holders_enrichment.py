"""Bounded fund enrichment using the pinned UZI fund screening/statistics.

Official contracts: fund_basic (doc 19), fund_manager (208), fund_nav (119),
fund_portfolio (121) at https://tushare.pro/document/2?doc_id=<id>.
Current fund names are lookup metadata, not historical classification proof.
"""
from __future__ import annotations

import ast
import math
import os
from copy import deepcopy
from datetime import date, datetime, time, timedelta, timezone
from functools import lru_cache
from pathlib import Path
from time import monotonic
from types import SimpleNamespace

import pandas as pd

from research_system.adapters.tushare.queries import query_rows, record_query_failure
from research_system.adapters.vendors.provider_execution import SourceFailure
from research_system.common.numbers import to_float
from research_system.common.symbols import normalize_code
from research_system.contracts.providers import ProviderError

_CHINA = timezone(timedelta(hours=8))
_STATS = ("return_5y", "annualized_5y", "max_drawdown", "sharpe", "nav_history")


@lru_cache(maxsize=1)
def _native_code():
    """Compile only pure native rules; never import native acquisition/cache."""
    path = Path(__file__).resolve().parents[3] / "domain_packs/finance_ashare/vendor/uzi_3_9_2/scripts/fetch_fund_holders.py"
    tree = ast.parse(path.read_text())
    selected = [node for node in tree.body if isinstance(node, ast.FunctionDef) and node.name == "compute_fund_stats"]
    main = next(node for node in tree.body if isinstance(node, ast.FunctionDef) and node.name == "main")
    selected.extend(node for node in main.body if isinstance(node, ast.FunctionDef) and node.name in {"_is_active_fund", "_pos_pct", "_sort_key"})
    avatars = next(ast.literal_eval(node.value) for node in tree.body if isinstance(node, ast.Assign)
                   and any(isinstance(target, ast.Name) and target.id == "MANAGER_AVATAR_MAP" for target in node.targets))
    return compile(ast.Module(body=selected, type_ignores=[]), str(path), "exec"), avatars


def _rules(target, frame=None):
    code, avatars = _native_code()
    namespace = {"math": math, "datetime": SimpleNamespace(now=lambda: datetime.combine(target, time.min)),
                 "ak": SimpleNamespace(fund_open_fund_info_em=lambda **_kwargs: frame)}
    exec(code, namespace)
    return namespace, avatars


def _day(value):
    text = str(value or "").strip().replace("-", "").replace("/", "")[:8]
    try:
        return datetime.strptime(text, "%Y%m%d").date()
    except ValueError:
        return None


def _visible(q, value):
    day = _day(value)
    if day is None or day > q.target:
        return False
    cutoff = getattr(q, "cutoff_at", None)
    if cutoff is not None:
        try:
            cutoff = datetime.fromisoformat(cutoff) if isinstance(cutoff, str) else cutoff
            local = cutoff.astimezone(_CHINA)
            # Daily publication fields cannot establish same-day intraday availability.
            if day > local.date() or day == local.date() and local.time() < time(23, 59, 59):
                return False
        except (ValueError, TypeError, AttributeError):
            return False
    return True


def _error(q, api, kind):
    entry = {"api": api, "error_type": kind}
    if entry not in q.errors:
        q.errors.append(entry)


def _rows(q, api, **params):
    if monotonic() + 0.15 >= getattr(q, "deadline", float("inf")):
        _error(q, api, "SourceBudgetExhausted")
        return []
    try:
        records = query_rows(q, api, optional=True, **params)
    except ProviderError as exc:
        record_query_failure(exc)
        _error(q, api, exc.error_type if isinstance(exc, SourceFailure) else type(exc).__name__)
        return []
    return records


def _provenance(origin, method, *fields):
    return {"origin": origin, "method": method, "source_fields": list(fields)}


def _basic_lookup(q, codes):
    result = {}
    markets = sorted({"O" if code.endswith(".OF") else "E" for code in codes})
    for market in markets:
        # fund_basic documents 15,000 rows/call. Two bounded pages cover most
        # universes; missing names remain unknown instead of defaulting active.
        for offset in (0, 15000):
            rows = _rows(q, "fund_basic", market=market, limit=15000, offset=offset,
                         fields="ts_code,name,fund_type,invest_type,type,found_date,issue_date,market")
            for row in rows:
                code = normalize_code(row.get("ts_code"))
                if code in codes:
                    result[code] = dict(row)
            if len(rows) < 15000 or codes.issubset(result):
                break
            if offset:
                _error(q, "fund_basic", "ResponseTruncated")
    return result


def _manager_rows(q, selected):
    codes = {normalize_code(row["ts_code"]) for row in selected}
    if not codes:
        return {}
    rows = _rows(q, "fund_manager", ts_code=",".join(sorted(codes)), paginate=True,
                 fields="ts_code,ann_date,name,begin_date,end_date")
    groups = {}
    for row in rows:
        code = normalize_code(row.get("ts_code"))
        begin, end = _day(row.get("begin_date")), _day(row.get("end_date"))
        if (code not in codes or not row.get("name") or not _visible(q, row.get("ann_date"))
                or begin is None or begin > q.target or end is not None and end <= q.target):
            continue
        # For repeated disclosures of the same tenure retain its latest visible record.
        key = (str(row["name"]), begin.isoformat())
        records = groups.setdefault(code, {})
        prior = records.get(key)
        if prior is None or _day(row["ann_date"]) > _day(prior["ann_date"]):
            stored_row = dict(row)
            if end is not None and end > q.target:
                # Scrub post-cutoff departure dates backfilled into active tenures.
                stored_row["end_date"] = None
            records[key] = stored_row
    return {code: list(rows.values()) for code, rows in groups.items()}


def _nav_stats(q, code):
    rows = _rows(q, "fund_nav", ts_code=code, end_date=q.target.strftime("%Y%m%d"),
                 paginate=True, fields="ts_code,ann_date,nav_date,accum_nav")
    retained = {}
    for row in rows:
        if (normalize_code(row.get("ts_code")) != code or not _visible(q, row.get("ann_date"))
                or not _visible(q, row.get("nav_date"))):
            continue
        value = to_float(row.get("accum_nav"))
        if value is None or value <= 0:
            continue
        day = _day(row["nav_date"])
        prior = retained.get(day)
        if prior is None or _day(row["ann_date"]) > _day(prior["ann_date"]):
            retained[day] = dict(row)
    visible = [retained[day] for day in sorted(retained)]
    frame = pd.DataFrame([{"净值日期": _day(row["nav_date"]).isoformat(), "累计净值": float(row["accum_nav"])} for row in visible],
                         columns=["净值日期", "累计净值"])
    rules, _ = _rules(q.target, frame)
    stats = rules["compute_fund_stats"](code.split(".")[0])
    if not stats or stats.get("error"):
        return {}, visible
    return stats, visible



def _portfolio_details(q, ticker, code, period):
    """Derive only from visible disclosed stock rows, never from empty replies."""
    end = _day(period)
    if end is None:
        return {}, []
    quarter = end.year * 4 + (end.month - 1) // 3
    periods = []
    for index in range(quarter, quarter - 8, -1):
        year, offset = divmod(index, 4)
        periods.append(date(year, (offset + 1) * 3, (31, 30, 30, 31)[offset]))
    if end != periods[0]:
        return {}, []
    rows = _rows(q, "fund_portfolio", ts_code=code, start_date=periods[-1].strftime("%Y%m%d"),
                 end_date=end.strftime("%Y%m%d"), paginate=True,
                 fields="ts_code,ann_date,end_date,symbol,mkv,amount,stk_mkv_ratio,stk_float_ratio")
    retained = {}
    for row in rows:
        day = _day(row.get("end_date"))
        symbol = normalize_code(row.get("symbol"))
        if (normalize_code(row.get("ts_code")) != code or not symbol or day not in periods
                or not _visible(q, row.get("ann_date"))):
            continue
        key = (day, symbol)
        prior = retained.get(key)
        if prior is None or _day(row["ann_date"]) > _day(prior["ann_date"]):
            retained[key] = dict(row)
    current = retained.get((end, normalize_code(ticker)))
    if current is None:
        return {}, list(retained.values())
    details = {}
    same_period = [row for (day, _), row in retained.items() if day == end]
    market_values = [to_float(row.get("mkv")) for row in same_period]
    current_value = to_float(current.get("mkv"))
    if (current_value is not None and current_value > 0
            and all(value is not None and value >= 0 for value in market_values)):
        details["rank_in_fund"] = 1 + sum(value > current_value for value in market_values)
        details["rank_in_fund_basis"] = "rank by reported stock market value among this period's disclosed stock positions; ties share rank"
    count = 0
    for day in periods:
        if (day, normalize_code(ticker)) not in retained:
            break
        count += 1
    if count:
        details["holding_quarters"] = count
        details["holding_quarters_basis"] = "observed consecutive disclosed quarters (lower bound, maximum 8); missing disclosure is not proof of no holding"
    previous = retained.get((periods[1], normalize_code(ticker)))
    current_ratio = to_float(current.get("stk_float_ratio"))
    previous_ratio = to_float(previous.get("stk_float_ratio")) if previous else None
    if current_ratio is not None and previous_ratio is not None:
        details["position_trend"] = "加仓" if current_ratio > previous_ratio else "减仓" if current_ratio < previous_ratio else "持平"
        details["position_trend_basis"] = "latest vs immediately previous disclosed quarter's stk_float_ratio, matching native percentage basis"
    details["holding_observation_period"] = end.isoformat()
    return details, list(retained.values())

def enrich_fund_holders(q, ticker, data, historical=False):
    """Return existing holdings plus affordable, dated native fund details.

    full_stats_count is native's selected work count, not successful NAV count.
    Counts cover only holdings with an acquired name. Current fund_basic names
    may classify historical holdings, with their time limitation disclosed;
    holding announcements and NAV evidence still require cutoff visibility.
    """
    result = deepcopy(data)
    funds = [dict(row) for row in data.get("funds") or [] if row.get("fund_code")]
    if not funds:
        return result
    codes = {normalize_code(row["fund_code"]) for row in funds}
    lookup = _basic_lookup(q, codes)
    rules, avatars = _rules(q.target)
    raw = {normalize_code(row.get("ts_code")): row for row in data.get("fund_portfolio_raw") or []
           if normalize_code(row.get("symbol")) == normalize_code(ticker)}
    known, candidates, unknown, passive = [], [], [], []
    current_names, dated_names = [], []
    for fund in funds:
        code = normalize_code(fund["fund_code"])
        original = raw.get(code, {})
        metadata = lookup.get(code, {})
        proved_name = (original.get("fund_name") or original.get("基金名称")) if _visible(q, original.get("ann_date")) else None
        name = str(proved_name or metadata.get("name") or "").strip()
        vintage = "dated_holding" if proved_name else "current_lookup"
        if not name:
            unknown.append(code)
            continue
        known.append(code)
        (dated_names if proved_name else current_names).append(code)
        active = rules["_is_active_fund"](name)
        if not active:
            passive.append(code)
            continue
        pct = to_float(fund.get("position_pct"))
        # Unlike native's generic fallback, do not silently substitute the
        # share-of-float ratio for the stock-market-value ratio.
        holder = {"基金代码": code.split(".")[0], "基金名称": name, "占市值比例": pct,
                  "ts_code": code, "classification_vintage": vintage,
                  "fund_type": metadata.get("fund_type"), "invest_type": metadata.get("invest_type"),
                  "name_evidence": {"source": "fund_portfolio" if proved_name else "fund_basic",
                                    "ann_date": original.get("ann_date") if proved_name else None}}
        candidates.append(holder)
    candidates.sort(key=rules["_pos_pct"], reverse=True)
    try:
        top_n = max(0, int(os.environ.get("UZI_FUND_STATS_TOP", "20")))
    except ValueError:
        top_n = 20
    selected = candidates[:top_n]
    manager_data = _manager_rows(q, selected)
    manager_list, nav_evidence, success = [], {}, 0
    for index, holder in enumerate(candidates):
        code = holder["ts_code"]
        names = list(dict.fromkeys(str(row["name"]) for row in manager_data.get(code, [])))
        name = "、".join(names) or "—"
        row = {"name": name, "manager_names": names, "fund_name": holder["基金名称"],
               "fund_code": holder["基金代码"], "ts_code": code,
               "avatar": avatars.get(name, ""), "position_pct": to_float(holder["占市值比例"]),
               "position_pct_basis": "fund_portfolio.stk_mkv_ratio (share of stock market value)",
               "fund_url": f"https://fund.eastmoney.com/{holder['基金代码']}.html",
               "classification_vintage": holder["classification_vintage"],
               "manager_tenures": manager_data.get(code, []), "_row_type": "lite",
               "return_5y": None, "annualized_5y": None, "max_drawdown": None,
               "sharpe": None, "nav_history": [], "peer_rank_pct": None,
               "rank_in_fund": None, "holding_quarters": None, "position_trend": None,
               "holding_detail_gaps": {"rank_in_fund": "full same-period fund portfolio not yet evidenced",
                                       "holding_quarters": "consecutive disclosed quarters not yet evidenced",
                                       "position_trend": "adjacent disclosed quarter ratios not yet evidenced"}}
        if index < len(selected):
            stats, evidence = _nav_stats(q, code)
            if evidence:
                nav_evidence[code] = evidence
            if stats:
                row.update(stats, _row_type="full")
                success += 1
            else:
                row["_stats_note"] = "fund stats 不可用（网络、预算或数据不足）"
        manager_list.append(row)
    # Spend only the budget remaining after manager/NAV work, on the same
    # native Top N. Never query every fund or let this erase existing stats.
    portfolio_evidence = {}
    by_code = {row["ts_code"]: row for row in manager_list}
    for holder in selected:
        code = holder["ts_code"]
        period = raw.get(code, {}).get("end_date") or data.get("reporting_period")
        details, evidence = _portfolio_details(q, ticker, code, period)
        if evidence:
            portfolio_evidence[code] = evidence
        if details:
            by_code[code].update(details)
            for field in ("rank_in_fund", "holding_quarters", "position_trend"):
                if details.get(field) is not None:
                    by_code[code]["holding_detail_gaps"].pop(field, None)
    manager_list.sort(key=rules["_sort_key"])
    provenance = dict(result.get("_field_provenance") or {})
    count_label = ("按已取得名称筛选（含当前名称）" if current_names and dated_names else
                   "按当前名称筛选" if current_names else "按截止日前披露名称筛选")
    unmatched_note = f"未匹配名称：{len(unknown)} 条，未参与分类统计。"
    limitation = ("使用当前名称，未确认这些基金在历史截止日的名称是否相同；"
                  "不代表严格验证的历史主动基金总数。" if historical and current_names else None)
    result.update(
        fund_basic_lookup=list(lookup.values()), fund_manager_disclosures=manager_data,
        fund_nav_evidence=nav_evidence, fund_portfolio_history_evidence=portfolio_evidence,
        fund_classification={"basis": "native UZI fund-name exclusion markers", "historical": historical,
                             "known_count": len(known), "unknown_count": len(unknown),
                             "unmatched_name_count": len(unknown), "unmatched_name_codes": unknown,
                             "current_name_count": len(current_names), "dated_name_count": len(dated_names),
                             "historical_name_unverified_count": len(current_names) if historical else 0,
                             "count_scope": "matched_fund_names_only", "count_label": count_label,
                             "unmatched_name_note": unmatched_note,
                             "candidate_count": len(candidates), "candidate_vintage": "dated_holding_or_current_lookup",
                             "limitation": limitation},
    )
    if known:
        result.update(fund_managers=manager_list,
                      fund_details_by_code={row["ts_code"]: deepcopy(row) for row in manager_list},
                      fund_stats_selected_codes=[row["ts_code"] for row in selected],
                      full_stats_count=len(selected),
                      stats_success_count=success, lite_count=max(0, len(candidates) - len(selected)),
                      full_stats_count_basis="native selected Top N; see stats_success_count for acquired NAV statistics")
        provenance["fund_managers"] = _provenance("derived", "native fund-name screen, position sort and NAV statistics",
                                                  "fund_portfolio", "fund_basic", "fund_manager", "fund_nav.accum_nav")
        for field in ("full_stats_count", "stats_success_count", "lite_count"):
            provenance[field] = _provenance("derived", "native selected/actual row count", "fund_managers")
        for field in _STATS:
            provenance[f"fund_managers[].{field}"] = _provenance("derived", "pinned compute_fund_stats; clock=as_of_date", "fund_nav.accum_nav", "fund_nav.nav_date", "fund_nav.ann_date")
        provenance["fund_managers[].name"] = _provenance("direct", "visible announcement and active tenure", "fund_manager.name", "fund_manager.ann_date", "fund_manager.begin_date", "fund_manager.end_date")
        provenance["fund_managers[].position_pct"] = _provenance("direct", "unchanged stock-market-value ratio", "fund_portfolio.stk_mkv_ratio")
        for field, method, value in (
            ("rank_in_fund", "reported same-period stock market value rank (ties share rank)", "mkv"),
            ("holding_quarters", "consecutive disclosed quarters, lower bound, maximum 8", "symbol"),
            ("position_trend", "latest vs adjacent previous quarter's float-share ratio", "stk_float_ratio"),
        ):
            provenance[f"fund_managers[].{field}"] = _provenance("derived", method, "fund_portfolio." + value, "fund_portfolio.ann_date", "fund_portfolio.end_date")
        for row in manager_list:
            for field in (*_STATS, "name", "position_pct", "rank_in_fund", "holding_quarters", "position_trend"):
                detail = provenance.get(f"fund_managers[].{field}")
                if detail and row.get(field) not in (None, "", [], {}):
                    provenance[f"fund_details_by_code.{row['ts_code']}.{field}"] = dict(detail)
    if known:
        result["active_funds_count"] = len(candidates)
        result["active_funds_count_basis"] = count_label
        result["active_funds_count_note"] = unmatched_note + (limitation or "")
        result["passive_funds_filtered"] = len(passive)
        name_fields = (["fund_portfolio.fund_name"] if dated_names else []) + (["fund_basic.name"] if current_names else [])
        for field in ("active_funds_count", "passive_funds_filtered"):
            provenance[field] = {**_provenance("derived", "native fund-name exclusion markers; matched names only", *name_fields),
                                 "count_scope": "matched_fund_names_only", "classification_label": count_label,
                                 "historical_name_unverified_count": len(current_names) if historical else 0}
    result["_field_provenance"] = provenance
    return result


def finalize_fund_holders(data):
    """Project identifier-merged details into the existing list, retaining scope/order.

    An outer priority merge may fill missing NAV/name fields from another
    endpoint. It must not append that endpoint's different candidate universe.
    """
    details = data.get("fund_details_by_code")
    if not isinstance(details, dict) or not isinstance(data.get("fund_managers"), list):
        return data
    result = deepcopy(data)
    rows = []
    for original in result["fund_managers"]:
        code = normalize_code(original.get("ts_code") or original.get("fund_code"))
        detail = details.get(code)
        if detail is None and "." not in code:
            matches = [value for key, value in details.items() if key.split(".")[0] == code]
            detail = matches[0] if len(matches) == 1 else None
        row = {**original, **deepcopy(detail or {})}
        row["_row_type"] = "full" if to_float(row.get("return_5y")) is not None else "lite"
        if row["_row_type"] == "full":
            row.pop("_stats_note", None)
        gaps = row.get("holding_detail_gaps")
        if isinstance(gaps, dict):
            for field in ("rank_in_fund", "holding_quarters", "position_trend"):
                if row.get(field) not in (None, "", "—"):
                    gaps.pop(field, None)
        rows.append(row)
    result["fund_managers"] = rows
    result["stats_success_count"] = sum(row["_row_type"] == "full" for row in rows)
    return result


__all__ = ["enrich_fund_holders", "finalize_fund_holders"]
