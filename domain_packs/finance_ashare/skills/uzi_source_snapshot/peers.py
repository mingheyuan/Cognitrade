"""Resolve global and domestic comparison groups and read the first five local ROEs."""

from __future__ import annotations

from collections.abc import Callable, Iterable, Mapping
from datetime import date
from typing import Protocol, cast

from pandas import DataFrame

from domain_packs.finance_ashare.skills.uzi_source_snapshot.profiles import (
    ProfileSources,
    SnapshotQuery,
    parse_fields,
)
from domain_packs.finance_ashare.skills.uzi_source_snapshot.research import (
    parse_results,
    parse_sources,
    parse_trace,
)
from research_system.adapters.akshare.queries import table_error_type, table_failure
from research_system.adapters.akshare.sector import AkShareSectorAdapter
from research_system.adapters.vendors.akshare_utils import (
    coerce_numeric,
)
from research_system.adapters.vendors.provider_execution import RESPONSE_ERRORS
from research_system.runtime.event_store import record_runtime_failure


class PeerSources(ProfileSources, Protocol):
    def _enrich_local_peer_roe(
        self, *, target_symbol: str, peers: list[dict[str, object]]
    ) -> tuple[list[dict[str, object]], dict[str, object], list[dict[str, object]]]: ...


class GlobalComparison(Protocol):
    def __call__(self, symbol: str, *, basic: dict[str, str], limit: int) -> dict[str, object]: ...


def _global_comparison(
    symbol: str,
    target_name: str,
    target_industry: str,
    as_of_date: date | None,
    enabled: Callable[[], bool],
    fetch: GlobalComparison,
) -> tuple[dict[str, object], dict[str, object]]:
    global_comparison: dict[str, object]
    global_trace: dict[str, object]
    if as_of_date is not None:
        global_comparison = {
            "conclusion_status": "historical_unavailable",
            "peer_count": 0,
            "peers": [],
        }
        global_trace = {
            "source_id": "yfinance",
            "status": "not_queried",
            "reason_code": "current_only",
        }
    elif not enabled():
        global_comparison = {
            "conclusion_status": "disabled",
            "peer_count": 0,
            "peers": [],
        }
        global_trace = {"source_id": "yfinance", "status": "disabled"}
    elif not target_name or not target_industry:
        global_comparison = {
            "conclusion_status": "insufficient_target_profile",
            "peer_count": 0,
            "peers": [],
            "data_gap": ["global_peer_target_name_or_industry_missing"],
        }
        global_trace = {
            "source_id": "yfinance",
            "status": "no_data",
            "reason": "target_profile_missing",
        }
    else:
        try:
            global_comparison = fetch(
                symbol,
                basic={"name": target_name, "industry": target_industry},
                limit=8,
            )
            global_trace = {
                "source_id": "yfinance",
                "status": "available" if global_comparison.get("peer_count") else "no_data",
                "count": int(cast(int | str, global_comparison.get("peer_count") or 0)),
            }
        except RESPONSE_ERRORS as exc:
            record_runtime_failure("snapshots.global_peers", exc)
            global_comparison = {
                "conclusion_status": "unavailable",
                "peer_count": 0,
                "peers": [],
                "error_type": exc.__class__.__name__,
                "data_gap": ["global_peer_provider_unavailable"],
            }
            global_trace = {
                "source_id": "yfinance",
                "status": "provider_unavailable",
                "error_type": exc.__class__.__name__,
            }
    return global_comparison, global_trace


def _constituents(
    request: SnapshotQuery,
    context: Mapping[str, object],
    adapter: type[AkShareSectorAdapter],
    limit: int,
    operation: str,
) -> list[dict[str, object]]:
    resolved = parse_fields(context.get("resolved_sector"))
    sector: dict[str, object] = {}
    if request.as_of_date is None and context.get("industry"):
        try:
            sector = adapter().get_sector_snapshot(
                query=str(context.get("industry") or request.symbol),
                sector_name=str(resolved.get("sector_name") or ""),
                sector_type=str(resolved.get("sector_type") or "industry"),
            )
        except RESPONSE_ERRORS as exc:
            record_runtime_failure(operation, exc)
    facts = parse_fields(sector.get("facts")) if isinstance(sector, dict) else {}
    raw = facts.get("top_constituents")
    rows = list(cast(Iterable[object], raw)) if raw else []
    return [
        dict(row)
        for row in rows
        if isinstance(row, dict) and str(row.get("symbol") or row.get("代码") or "") != request.symbol
    ][:limit]


def collect_similar(
    self: PeerSources, request: SnapshotQuery, adapter: type[AkShareSectorAdapter]
) -> dict[str, object]:
    context = request.industry(self)
    similar = _constituents(request, context, adapter, 4, "snapshots.industry_sector")
    return {
        "industry": context.get("industry"),
        "similar_stocks": similar,
        "availability": "available" if similar else "data_gap",
        "data_gap": [] if similar else ["similar_stocks_missing"],
        "_source": {
            "vendor": "akshare",
            "provider_id": "akshare_similar_stocks",
            "source_id": "em_data",
        },
        "_source_trace": [
            {
                "source_id": "em_data",
                "status": "available" if similar else "no_data",
                "count": len(similar),
            }
        ],
    }


def collect_peers(
    self: PeerSources,
    request: SnapshotQuery,
    fundamental: dict[str, object],
    adapter: type[AkShareSectorAdapter],
    enabled: Callable[[], bool],
    fetch: GlobalComparison,
) -> dict[str, object]:
    symbol, as_of_date = request.symbol, request.as_of_date
    facts = parse_fields(fundamental.get("facts"))
    info = parse_fields(facts.get("info"))
    context = request.industry(self)
    target_name = next(
        (
            str(info.get(key) or "").strip()
            for key in ("股票简称", "名称", "公司名称", "longName", "shortName")
            if str(info.get(key) or "").strip()
        ),
        "",
    )
    target_industry = str(context.get("industry") or info.get("industry") or "").strip()
    from research_system.market_data.fixed_pit_inputs import (
        fixed_historical_profile,
    )

    fixed = fixed_historical_profile(request.dependencies, symbol=symbol, day=as_of_date)
    if fixed is not None:
        # Empty fixed fields stay empty; do not resurrect the old
        # provider's identity while rebuilding its consumers.
        target_name = str(fixed["data"].get("name") or "").strip()
        target_industry = str(fixed["data"].get("industry") or "").strip()
    global_comparison, global_trace = _global_comparison(
        symbol, target_name, target_industry, as_of_date, enabled, fetch
    )
    comparison = parse_fields(facts.get("bank_peer_comparison"))
    trace = parse_trace(fundamental)
    if not comparison:
        peers = _constituents(request, context, adapter, 10, "snapshots.peer_sector")
        if not peers:
            name = (
                target_name
                if fixed is not None
                else (info.get("股票简称") or info.get("名称") or info.get("公司名称"))
            )
            return _self_only(self, request, fundamental, context, name, global_comparison, global_trace)
        peers, roe_comparison, roe_trace = self._enrich_local_peer_roe(target_symbol=symbol, peers=peers)
        trace.extend(roe_trace)
        comparison = {
            "industry": context.get("industry"),
            "peers": peers,
            "roe_comparison": roe_comparison,
            "fallback_used": False,
        }
    return self._from_snapshot(
        fundamental,
        {
            "comparison": comparison,
            "global_peer_comparison": global_comparison,
            "availability": "available",
            "data_gap": [],
            "_source_trace": [*trace, global_trace],
        },
    )


def _self_only(
    self: PeerSources,
    request: SnapshotQuery,
    fundamental: dict[str, object],
    context: Mapping[str, object],
    name: object,
    global_comparison: dict[str, object],
    global_trace: dict[str, object],
) -> dict[str, object]:
    query, symbol, _, as_of_date = request
    search = self._historical_safe_search(
        query=f"{query} 同行业 可比公司 竞争对手",
        dimension="peers",
        historical=as_of_date is not None,
    )
    browser = self._historical_safe_browser(
        source_ids=("iwencai", "ths_f10"),
        symbol=symbol,
        query=query,
        historical=as_of_date is not None,
    )
    fallback_reason = (
        "basic.industry 缺失 · 仅返回公司自身"
        if not context.get("industry")
        else "行业成分数据缺失 · 仅返回公司自身"
    )
    results = parse_results(search)
    evidence = parse_sources(browser, "evidence")
    available = bool(results or evidence or global_comparison.get("peer_count"))
    return self._from_snapshot(
        fundamental,
        {
            "comparison": {
                "industry": context.get("industry"),
                "peers": [],
                "self_only": [{"symbol": symbol, "name": name}],
                "fallback_used": True,
                "fallback_reason": fallback_reason,
                "web_search": results,
                "browser_evidence": evidence,
            },
            "global_peer_comparison": global_comparison,
            "availability": "available" if available else "degraded",
            "data_gap": [] if available else ["peer_group_missing"],
            "degrade_reason": None if available else fallback_reason,
            "_source_trace": [
                *parse_trace(fundamental),
                *parse_trace(search),
                *parse_trace(browser),
                global_trace,
            ],
        },
    )


def _read_roe(frame: DataFrame | None) -> float | None:
    # SDK versions may return an incomplete table or omit the annual label.
    if frame is None or getattr(frame, "empty", True) or "ROEJQ" not in frame.columns:
        return None
    annual = frame
    if "REPORT_DATE_NAME" in frame.columns:
        selected = frame[frame["REPORT_DATE_NAME"].astype(str).str.contains("年报", na=False)]
        if not selected.empty:
            annual = selected
    roe = coerce_numeric(annual.iloc[-1].get("ROEJQ"))
    return round(float(roe), 2) if roe is not None else None


def enrich_local_peers(
    target_symbol: str, peers: list[dict[str, object]], fetch: Callable[[str], DataFrame | None]
) -> tuple[list[dict[str, object]], dict[str, object], list[dict[str, object]]]:
    normalized_peers = [dict(row) for row in peers]
    requested: list[tuple[str, dict[str, object] | None]] = [(target_symbol, None)]
    for row in normalized_peers[:5]:
        code = str(row.get("symbol") or row.get("code") or row.get("代码") or "").strip()
        if code:
            requested.append((code, row))
    for row in normalized_peers[5:]:
        row.setdefault("roe", None)
        row.setdefault("roe_status", "not_requested_outside_top5")

    values: dict[str, float | None] = {}
    trace: list[dict[str, object]] = []
    for raw_code, peer in requested:
        code = raw_code.split(".", 1)[0].zfill(6)
        market = "SH" if code.startswith(("6", "9")) else "SZ"
        try:
            roe = _read_roe(fetch(f"{code}.{market}"))
            status = "available" if roe is not None else "no_data"
        except RESPONSE_ERRORS as exc:
            record_runtime_failure("snapshots.peer_roe", exc)
            roe = None
            status = "provider_unavailable"
            trace.append(
                {
                    "source_id": "em_data.finance_analysis_indicator",
                    "status": status,
                    "symbol": code,
                    "error_type": table_error_type(table_failure(exc)),
                }
            )
        else:
            trace.append(
                {
                    "source_id": "em_data.finance_analysis_indicator",
                    "status": status,
                    "symbol": code,
                }
            )
        values[code] = roe
        if peer is not None:
            peer["roe"] = roe
            peer["roe_status"] = status
    peer_values = [
        float(cast(float, row["roe"])) for row in normalized_peers[:5] if row.get("roe") is not None
    ]
    target_code = target_symbol.split(".", 1)[0].zfill(6)
    return (
        normalized_peers,
        {
            "metric": "roe",
            "higher_is_better": True,
            "target": values.get(target_code),
            "peer_average": round(sum(peer_values) / len(peer_values), 2) if peer_values else None,
            "peer_count": len(peer_values),
            "requested_peer_count": min(len(normalized_peers), 5),
            "source_id": "em_data.finance_analysis_indicator",
        },
        trace,
    )
