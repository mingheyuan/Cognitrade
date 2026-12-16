"""Bounded fund enrichment using the pinned UZI fund screening/statistics.

Official contracts: fund_basic (doc 19), fund_manager (208), fund_nav (119),
fund_portfolio (121) at https://tushare.pro/document/2?doc_id=<id>.
Current fund names are lookup metadata, not historical classification proof.
"""

from __future__ import annotations

import ast
import math
import os
from collections.abc import Callable
from copy import deepcopy
from dataclasses import dataclass
from dataclasses import field as data_field
from datetime import date, datetime, time, timedelta, timezone
from functools import lru_cache
from pathlib import Path
from time import monotonic
from types import CodeType, SimpleNamespace
from typing import Protocol, TypedDict, TypeVar, cast

import pandas as pd

from research_system.adapters.tushare.queries import (
    Rows,
    RowSource,
    query_rows,
    record_query_failure,
)
from research_system.adapters.tushare.session import DimensionQueries
from research_system.adapters.vendors.provider_execution import SourceFailure
from research_system.common.numbers import (
    to_float,
    to_nonnegative_float,
    to_positive_float,
)
from research_system.common.records import parse_optional_record
from research_system.common.symbols import normalize_code
from research_system.contracts.providers import ProviderError

_CHINA = timezone(timedelta(hours=8))
_STATS = ("return_5y", "annualized_5y", "max_drawdown", "sharpe", "nav_history")


Row = dict[str, object]
RowIndex = dict[str, Row]
_K = TypeVar("_K")
_T = TypeVar("_T")


class FundQueries(RowSource, Protocol):
    target: date
    errors: list[dict[str, str]]


class _Rules(TypedDict):
    compute_fund_stats: Callable[[str], Row]
    _is_active_fund: Callable[[str], bool]
    _pos_pct: Callable[[Row], float]
    _sort_key: Callable[[Row], tuple[int, float, float]]


@dataclass
class _Selection:
    candidates: Rows = data_field(default_factory=list)
    unknown: list[str] = data_field(default_factory=list)
    passive: int = 0
    current_names: int = 0
    dated_names: int = 0

    @property
    def known(self) -> int:
        return self.current_names + self.dated_names

    @property
    def label(self) -> str:
        if self.current_names:
            return "按已取得名称筛选（含当前名称）" if self.dated_names else "按当前名称筛选"
        return "按截止日前披露名称筛选"


@dataclass
class _Managers:
    disclosures: dict[str, Rows]
    rows: Rows = data_field(default_factory=list)
    nav_evidence: dict[str, Rows] = data_field(default_factory=dict)
    portfolios: dict[str, Rows] = data_field(default_factory=dict)
    success: int = 0


@lru_cache(maxsize=1)
def _native_code() -> tuple[CodeType, dict[str, str]]:
    """Compile only pure native rules; never import native acquisition/cache."""
    path = (
        Path(__file__).resolve().parents[3]
        / "domain_packs/finance_ashare/vendor/uzi_3_9_2/scripts/fetch_fund_holders.py"
    )
    tree = ast.parse(path.read_text())
    selected: list[ast.stmt] = [
        node for node in tree.body if isinstance(node, ast.FunctionDef) and node.name == "compute_fund_stats"
    ]
    main = next(node for node in tree.body if isinstance(node, ast.FunctionDef) and node.name == "main")
    selected.extend(
        node
        for node in main.body
        if isinstance(node, ast.FunctionDef) and node.name in {"_is_active_fund", "_pos_pct", "_sort_key"}
    )
    avatars = next(
        ast.literal_eval(node.value)
        for node in tree.body
        if isinstance(node, ast.Assign)
        and any(isinstance(target, ast.Name) and target.id == "MANAGER_AVATAR_MAP" for target in node.targets)
    )
    return compile(ast.Module(body=selected, type_ignores=[]), str(path), "exec"), avatars


def _rules(target: date, frame: pd.DataFrame | None = None) -> tuple[_Rules, dict[str, str]]:
    code, avatars = _native_code()
    namespace: dict[str, object] = {
        "math": math,
        "datetime": SimpleNamespace(now=lambda: datetime.combine(target, time.min)),
        "ak": SimpleNamespace(fund_open_fund_info_em=lambda **_kwargs: frame),
    }
    exec(code, namespace)
    return cast(_Rules, namespace), avatars


def _parse_disclosure_day(value: object) -> date | None:
    text = str(value or "").strip().replace("-", "").replace("/", "")[:8]
    try:
        day = datetime.strptime(text, "%Y%m%d").date()
    except ValueError:
        # Invalid provider dates cannot establish visibility.
        day = None
    return day


def _visible_day(q: FundQueries, value: object) -> date | None:
    day = _parse_disclosure_day(value)
    if day is None or day > q.target:
        return None
    # Injected row sources can specify only a target day.
    cutoff = q.cutoff_at if isinstance(q, DimensionQueries) else getattr(q, "cutoff_at", None)
    if cutoff is None:
        return day
    try:
        instant = datetime.fromisoformat(cutoff) if isinstance(cutoff, str) else cutoff
        local = instant.astimezone(_CHINA)
    except (ValueError, TypeError, AttributeError):
        # An invalid external cutoff excludes all dated observations.
        day = None
    else:
        # Daily disclosures cannot prove intraday availability.
        if day > local.date() or day == local.date() and local.time() < time(23, 59, 59):
            day = None
    return day


def _error(q: FundQueries, api: str, kind: str) -> None:
    entry = {"api": api, "error_type": kind}
    if entry not in q.errors:
        q.errors.append(entry)


def _rows(q: FundQueries, api: str, **params: object) -> Rows:
    # External row sources may not participate in the shared deadline.
    deadline = q.deadline if isinstance(q, DimensionQueries) else getattr(q, "deadline", math.inf)
    if monotonic() + 0.15 >= deadline:
        _error(q, api, "SourceBudgetExhausted")
        return []
    try:
        records = query_rows(q, api, optional=True, **params)
    except ProviderError as exc:
        record_query_failure(exc)
        _error(q, api, exc.error_type if isinstance(exc, SourceFailure) else type(exc).__name__)
        return []
    return records


def _provenance(origin: str, method: str, *fields: str) -> Row:
    return {"origin": origin, "method": method, "source_fields": list(fields)}


def _basic_lookup(q: FundQueries, codes: set[str]) -> RowIndex:
    result = {}
    markets = sorted({"O" if code.endswith(".OF") else "E" for code in codes})
    for market in markets:
        # fund_basic documents 15,000 rows/call. Two bounded pages cover most
        # universes; missing names remain unknown instead of defaulting active.
        for offset in (0, 15000):
            rows = _rows(
                q,
                "fund_basic",
                market=market,
                limit=15000,
                offset=offset,
                fields="ts_code,name,fund_type,invest_type,type,found_date,issue_date,market",
            )
            for row in rows:
                code = normalize_code(row.get("ts_code"))
                if code in codes:
                    result[code] = dict(row)
            if len(rows) < 15000 or codes.issubset(result):
                break
            if offset:
                _error(q, "fund_basic", "ResponseTruncated")
    return result


def _retain_latest(records: dict[_K, tuple[date, _T]], key: _K, announced: date, row: _T) -> None:
    prior = records.get(key)
    if prior is None or announced > prior[0]:
        records[key] = (announced, row)


def _manager_rows(q: FundQueries, selected: Rows) -> dict[str, Rows]:
    codes = {normalize_code(row["ts_code"]) for row in selected}
    if not codes:
        return {}
    rows = _rows(
        q,
        "fund_manager",
        ts_code=",".join(sorted(codes)),
        paginate=True,
        fields="ts_code,ann_date,name,begin_date,end_date",
    )
    groups: dict[str, dict[tuple[str, date], tuple[date, Row]]] = {}
    for row in rows:
        code = normalize_code(row.get("ts_code"))
        begin = _parse_disclosure_day(row.get("begin_date"))
        end = _parse_disclosure_day(row.get("end_date"))
        if code not in codes or not row.get("name"):
            continue
        announced = _visible_day(q, row.get("ann_date"))
        if announced is None or begin is None or begin > q.target or end is not None and end <= q.target:
            continue
        # Never expose a backfilled departure date on a currently active tenure.
        stored = dict(row)
        if end is not None:
            stored["end_date"] = None
        _retain_latest(groups.setdefault(code, {}), (str(row["name"]), begin), announced, stored)
    return {code: [row for _, row in records.values()] for code, records in groups.items()}


def _nav_stats(q: FundQueries, code: str) -> tuple[Row, Rows]:
    rows = _rows(
        q,
        "fund_nav",
        ts_code=code,
        end_date=q.target.strftime("%Y%m%d"),
        paginate=True,
        fields="ts_code,ann_date,nav_date,accum_nav",
    )
    retained: dict[date, tuple[date, tuple[Row, float]]] = {}
    for row in rows:
        if normalize_code(row.get("ts_code")) != code:
            continue
        announced = _visible_day(q, row.get("ann_date"))
        if announced is None:
            continue
        day = _visible_day(q, row.get("nav_date"))
        if day is None:
            continue
        value = to_positive_float(row.get("accum_nav"))
        if value is not None:
            _retain_latest(retained, day, announced, (dict(row), value))
    visible: Rows = []
    points: list[Row] = []
    for day, (_, (observation, nav)) in sorted(retained.items()):
        visible.append(observation)
        points.append({"净值日期": day.isoformat(), "累计净值": nav})
    frame = pd.DataFrame(points, columns=["净值日期", "累计净值"])
    rules, _ = _rules(q.target, frame)
    stats = rules["compute_fund_stats"](code.split(".", maxsplit=1)[0])
    if not stats or stats.get("error"):
        return {}, visible
    return stats, visible


def _portfolio_details(q: FundQueries, ticker: str, code: str, period: object) -> tuple[Row, Rows]:
    """Derive only from visible disclosed stock rows, never from empty replies."""
    end = _parse_disclosure_day(period)
    if end is None:
        return {}, []
    quarter = end.year * 4 + (end.month - 1) // 3
    periods = []
    for index in range(quarter, quarter - 8, -1):
        year, offset = divmod(index, 4)
        periods.append(date(year, (offset + 1) * 3, (31, 30, 30, 31)[offset]))
    if end != periods[0]:
        return {}, []
    rows = _rows(
        q,
        "fund_portfolio",
        ts_code=code,
        start_date=periods[-1].strftime("%Y%m%d"),
        end_date=end.strftime("%Y%m%d"),
        paginate=True,
        fields="ts_code,ann_date,end_date,symbol,mkv,amount,stk_mkv_ratio,stk_float_ratio",
    )
    records: dict[tuple[date, str], tuple[date, Row]] = {}
    for row in rows:
        day = _parse_disclosure_day(row.get("end_date"))
        symbol = normalize_code(row.get("symbol"))
        if normalize_code(row.get("ts_code")) != code or not symbol or day is None or day not in periods:
            continue
        announced = _visible_day(q, row.get("ann_date"))
        if announced is not None:
            _retain_latest(records, (day, symbol), announced, dict(row))
    retained = {key: row for key, (_, row) in records.items()}
    current = retained.get((end, normalize_code(ticker)))
    if current is None:
        return {}, list(retained.values())
    return _summarize_holding(retained, periods, normalize_code(ticker), current), list(retained.values())


def _summarize_holding(
    retained: dict[tuple[date, str], Row], periods: list[date], ticker: str, current: Row
) -> Row:
    end = periods[0]
    details: Row = {}
    market_values = [to_nonnegative_float(row.get("mkv")) for (day, _), row in retained.items() if day == end]
    current_value = to_positive_float(current.get("mkv"))
    if current_value is not None and None not in market_values:
        details["rank_in_fund"] = 1 + sum(value > current_value for value in cast(list[float], market_values))
        details["rank_in_fund_basis"] = (
            "rank by reported stock market value among this period's disclosed stock positions; ties share rank"
        )
    count = 0
    for day in periods:
        if (day, ticker) not in retained:
            break
        count += 1
    if count:
        details["holding_quarters"] = count
        details["holding_quarters_basis"] = (
            "observed consecutive disclosed quarters (lower bound, maximum 8); missing disclosure is not proof of no holding"
        )
    previous = retained.get((periods[1], ticker))
    current_ratio = to_float(current.get("stk_float_ratio"))
    previous_ratio = to_float(previous.get("stk_float_ratio")) if previous else None
    if current_ratio is not None and previous_ratio is not None:
        details["position_trend"] = (
            "加仓" if current_ratio > previous_ratio else "减仓" if current_ratio < previous_ratio else "持平"
        )
        details["position_trend_basis"] = (
            "latest vs immediately previous disclosed quarter's stk_float_ratio, matching native percentage basis"
        )
    details["holding_observation_period"] = end.isoformat()
    return details


def _classify(q: FundQueries, funds: Rows, lookup: RowIndex, raw: RowIndex, rules: _Rules) -> _Selection:
    selection = _Selection()
    for fund in funds:
        code = normalize_code(fund["fund_code"])
        original = raw.get(code)
        metadata = lookup.get(code)
        proved_name = None
        if original and _visible_day(q, original.get("ann_date")):
            proved_name = original.get("fund_name") or original.get("基金名称")
        name = str(proved_name or (metadata.get("name") if metadata else None) or "").strip()
        if not name:
            selection.unknown.append(code)
            continue
        if proved_name:
            selection.dated_names += 1
        else:
            selection.current_names += 1
        if not rules["_is_active_fund"](name):
            selection.passive += 1
            continue
        # Share of float is not interchangeable with the stock-market-value ratio.
        holder: Row = {
            "基金代码": code.split(".")[0],
            "基金名称": name,
            "占市值比例": to_float(fund.get("position_pct")),
            "ts_code": code,
            "classification_vintage": "dated_holding" if proved_name else "current_lookup",
            "fund_type": metadata.get("fund_type") if metadata else None,
            "invest_type": metadata.get("invest_type") if metadata else None,
            "name_evidence": {
                "source": "fund_portfolio" if proved_name else "fund_basic",
                "ann_date": original.get("ann_date") if proved_name and original else None,
            },
        }
        selection.candidates.append(holder)
    selection.candidates.sort(key=rules["_pos_pct"], reverse=True)
    return selection


def _select_candidates(candidates: Rows) -> Rows:
    try:
        top_n = max(0, int(os.environ.get("UZI_FUND_STATS_TOP", "20")))
    except ValueError:
        # Preserve the configured default for a non-integer environment setting.
        top_n = 20
    return candidates[:top_n]


def _manager_summary(holder: Row, code: str, tenures: Rows, avatars: dict[str, str]) -> Row:
    names = list(dict.fromkeys(str(row["name"]) for row in tenures))
    name = "、".join(names) or "—"
    return {
        "name": name,
        "manager_names": names,
        "fund_name": holder["基金名称"],
        "fund_code": holder["基金代码"],
        "ts_code": code,
        "avatar": avatars.get(name, ""),
        "position_pct": holder["占市值比例"],
        "position_pct_basis": "fund_portfolio.stk_mkv_ratio (share of stock market value)",
        "fund_url": f"https://fund.eastmoney.com/{holder['基金代码']}.html",
        "classification_vintage": holder["classification_vintage"],
        "manager_tenures": tenures,
        "_row_type": "lite",
        "return_5y": None,
        "annualized_5y": None,
        "max_drawdown": None,
        "sharpe": None,
        "nav_history": [],
        "peer_rank_pct": None,
        "rank_in_fund": None,
        "holding_quarters": None,
        "position_trend": None,
        "holding_detail_gaps": {
            "rank_in_fund": "full same-period fund portfolio not yet evidenced",
            "holding_quarters": "consecutive disclosed quarters not yet evidenced",
            "position_trend": "adjacent disclosed quarter ratios not yet evidenced",
        },
    }


def _collect_managers(q: FundQueries, candidates: Rows, selected: Rows, avatars: dict[str, str]) -> _Managers:
    managers = _Managers(_manager_rows(q, selected))
    for index, holder in enumerate(candidates):
        code = cast(str, holder["ts_code"])
        row = _manager_summary(holder, code, managers.disclosures.get(code, []), avatars)
        if index < len(selected):
            stats, evidence = _nav_stats(q, code)
            if evidence:
                managers.nav_evidence[code] = evidence
            if stats:
                row.update(stats, _row_type="full")
                managers.success += 1
            else:
                row["_stats_note"] = "fund stats 不可用（网络、预算或数据不足）"
        managers.rows.append(row)
    return managers


def _collect_portfolios(
    q: FundQueries, ticker: str, selected: Rows, managers: _Managers, raw: RowIndex, period: object
) -> None:
    # Only spend the budget left after manager and NAV queries on the same Top N.
    by_code = {row["ts_code"]: row for row in managers.rows}
    for holder in selected:
        code = cast(str, holder["ts_code"])
        original = raw.get(code)
        report_period = (original.get("end_date") if original else None) or period
        details, evidence = _portfolio_details(q, ticker, code, report_period)
        if evidence:
            managers.portfolios[code] = evidence
        if details:
            row = by_code[code]
            row.update(details)
            gaps = cast(Row, row["holding_detail_gaps"])
            for key in ("rank_in_fund", "holding_quarters", "position_trend"):
                if details.get(key) is not None:
                    gaps.pop(key, None)


def _manager_sources(manager_list: Rows, provenance: RowIndex) -> None:
    provenance["fund_managers"] = _provenance(
        "derived",
        "native fund-name screen, position sort and NAV statistics",
        "fund_portfolio",
        "fund_basic",
        "fund_manager",
        "fund_nav.accum_nav",
    )
    for field in ("full_stats_count", "stats_success_count", "lite_count"):
        provenance[field] = _provenance("derived", "native selected/actual row count", "fund_managers")
    for field in _STATS:
        provenance[f"fund_managers[].{field}"] = _provenance(
            "derived",
            "pinned compute_fund_stats; clock=as_of_date",
            "fund_nav.accum_nav",
            "fund_nav.nav_date",
            "fund_nav.ann_date",
        )
    provenance["fund_managers[].name"] = _provenance(
        "direct",
        "visible announcement and active tenure",
        "fund_manager.name",
        "fund_manager.ann_date",
        "fund_manager.begin_date",
        "fund_manager.end_date",
    )
    provenance["fund_managers[].position_pct"] = _provenance(
        "direct", "unchanged stock-market-value ratio", "fund_portfolio.stk_mkv_ratio"
    )
    for field, method, value in (
        ("rank_in_fund", "reported same-period stock market value rank (ties share rank)", "mkv"),
        ("holding_quarters", "consecutive disclosed quarters, lower bound, maximum 8", "symbol"),
        ("position_trend", "latest vs adjacent previous quarter's float-share ratio", "stk_float_ratio"),
    ):
        provenance[f"fund_managers[].{field}"] = _provenance(
            "derived", method, "fund_portfolio." + value, "fund_portfolio.ann_date", "fund_portfolio.end_date"
        )
    for row in manager_list:
        for field in (*_STATS, "name", "position_pct", "rank_in_fund", "holding_quarters", "position_trend"):
            detail = provenance.get(f"fund_managers[].{field}")
            if detail and row.get(field) not in (None, "", [], {}):
                provenance[f"fund_details_by_code.{row['ts_code']}.{field}"] = dict(detail)


def _add_classification(
    result: Row, historical: bool, lookup: RowIndex, selection: _Selection, managers: _Managers
) -> tuple[str, str | None]:
    current_names = selection.current_names
    count_label = selection.label
    unmatched_note = f"未匹配名称：{len(selection.unknown)} 条，未参与分类统计。"
    limitation = (
        "使用当前名称，未确认这些基金在历史截止日的名称是否相同；不代表严格验证的历史主动基金总数。"
        if historical and current_names
        else None
    )
    result.update(
        fund_basic_lookup=list(lookup.values()),
        fund_manager_disclosures=managers.disclosures,
        fund_nav_evidence=managers.nav_evidence,
        fund_portfolio_history_evidence=managers.portfolios,
        fund_classification={
            "basis": "native UZI fund-name exclusion markers",
            "historical": historical,
            "known_count": selection.known,
            "unknown_count": len(selection.unknown),
            "unmatched_name_count": len(selection.unknown),
            "unmatched_name_codes": selection.unknown,
            "current_name_count": current_names,
            "dated_name_count": selection.dated_names,
            "historical_name_unverified_count": current_names if historical else 0,
            "count_scope": "matched_fund_names_only",
            "count_label": count_label,
            "unmatched_name_note": unmatched_note,
            "candidate_count": len(selection.candidates),
            "candidate_vintage": "dated_holding_or_current_lookup",
            "limitation": limitation,
        },
    )
    return unmatched_note, limitation


def _add_counts(
    result: Row,
    historical: bool,
    selection: _Selection,
    provenance: RowIndex,
    unmatched_note: str,
    limitation: str | None,
) -> None:
    current_names = selection.current_names
    dated_names = selection.dated_names
    count_label = selection.label
    result["active_funds_count"] = len(selection.candidates)
    result["active_funds_count_basis"] = count_label
    result["active_funds_count_note"] = unmatched_note + (limitation or "")
    result["passive_funds_filtered"] = selection.passive
    name_fields = (["fund_portfolio.fund_name"] if dated_names else []) + (
        ["fund_basic.name"] if current_names else []
    )
    for field in ("active_funds_count", "passive_funds_filtered"):
        provenance[field] = {
            **_provenance("derived", "native fund-name exclusion markers; matched names only", *name_fields),
            "count_scope": "matched_fund_names_only",
            "classification_label": count_label,
            "historical_name_unverified_count": current_names if historical else 0,
        }


def enrich_fund_holders(q: FundQueries, ticker: str, data: Row, historical: bool = False) -> Row:
    """Return existing holdings plus affordable, dated native fund details.

    full_stats_count is native's selected work count, not successful NAV count.
    Counts cover only holdings with an acquired name. Current fund_basic names
    may classify historical holdings, with their time limitation disclosed;
    holding announcements and NAV evidence still require cutoff visibility.
    """
    result = deepcopy(data)
    source_funds = cast(Rows | None, data.get("funds"))
    funds = [row for row in source_funds if row.get("fund_code")] if source_funds else []
    if not funds:
        return result
    lookup = _basic_lookup(q, {normalize_code(row["fund_code"]) for row in funds})
    rules, avatars = _rules(q.target)
    holdings = cast(Rows | None, data.get("fund_portfolio_raw"))
    raw = (
        {
            normalize_code(row.get("ts_code")): row
            for row in holdings
            if normalize_code(row.get("symbol")) == normalize_code(ticker)
        }
        if holdings
        else {}
    )
    selection = _classify(q, funds, lookup, raw, rules)
    selected = _select_candidates(selection.candidates)
    managers = _collect_managers(q, selection.candidates, selected, avatars)
    _collect_portfolios(q, ticker, selected, managers, raw, data.get("reporting_period"))
    managers.rows.sort(key=rules["_sort_key"])
    sources = cast(RowIndex | None, result.get("_field_provenance"))
    provenance = dict(sources) if sources else {}
    unmatched_note, limitation = _add_classification(result, historical, lookup, selection, managers)
    if selection.known:
        result.update(
            fund_managers=managers.rows,
            fund_details_by_code={row["ts_code"]: deepcopy(row) for row in managers.rows},
            fund_stats_selected_codes=[row["ts_code"] for row in selected],
            full_stats_count=len(selected),
            stats_success_count=managers.success,
            lite_count=max(0, len(selection.candidates) - len(selected)),
            full_stats_count_basis="native selected Top N; see stats_success_count for acquired NAV statistics",
        )
        _manager_sources(managers.rows, provenance)
        _add_counts(result, historical, selection, provenance, unmatched_note, limitation)
    result["_field_provenance"] = provenance
    return result


def finalize_fund_holders(data: Row) -> Row:
    """Project identifier-merged details into the existing list, retaining scope/order.

    An outer priority merge may fill missing NAV/name fields from another
    endpoint. It must not append that endpoint's different candidate universe.
    """
    details = parse_optional_record(data.get("fund_details_by_code"))
    if details is None or not isinstance(data.get("fund_managers"), list):
        return data
    result = deepcopy(data)
    rows = []
    for original in cast(Rows, result["fund_managers"]):
        code = normalize_code(original.get("ts_code") or original.get("fund_code"))
        detail = details.get(code)
        if detail is None and "." not in code:
            matches = [value for key, value in details.items() if key.split(".")[0] == code]
            detail = matches[0] if len(matches) == 1 else None
        row = {**original, **deepcopy(cast(Row, detail))} if detail else dict(original)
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
