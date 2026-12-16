from __future__ import annotations

from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from typing import (
    NotRequired,
    TypedDict,
)

from domain_packs.finance_ashare.subagents.runtime_evidence import (
    report_evidence_item,
    snapshot_context,
    snapshot_quality,
)
from domain_packs.finance_ashare.subagents.runtime_inputs import (
    PackContext,
    index_records,
    integer_or_default,
    latest_artifact,
    node_inputs,
    parse_mapping,
    parse_records,
    parse_section,
    parse_values,
    required_investment_cycle,
    unique_source_refs,
    unique_strings,
)
from research_system.common.numbers import parse_float_with_missing_zero
from research_system.schemas.artifacts import ArtifactDraft

_SCREEN_STYLE_CRITERIA = {
    "value": (
        ("valuation_evidence", "valuation evidence", ("pe", "pb", "ps", "valuation")),
        ("liquidity", "reported turnover", ("amount",)),
    ),
    "growth": (
        (
            "growth_evidence",
            "reported growth evidence",
            ("revenue_growth", "profit_growth", "growth"),
        ),
        ("momentum", "reported price change", ("pct_change",)),
    ),
    "quality": (
        (
            "cashflow_or_profitability",
            "cash-flow or profitability evidence",
            ("operating_cash_flow", "roe", "net_profit"),
        ),
        ("fundamental_evidence", "financial abstract", ("financial_abstract",)),
    ),
    "gulp": (
        (
            "growth_evidence",
            "reported growth evidence",
            ("revenue_growth", "profit_growth", "growth"),
        ),
        ("valuation_evidence", "valuation evidence", ("pe", "pb", "ps", "valuation")),
        ("liquidity", "reported turnover", ("amount",)),
    ),
    "short": (
        ("market_risk", "reported price change", ("pct_change",)),
        ("disclosure_risk", "disclosure evidence", ("notice_count",)),
    ),
}


class _Candidate(TypedDict):
    symbol: str
    name: str
    latest_price: float | None
    latest_pct_change: float | None
    latest_amount: float | None
    notice_count: int
    has_financial_abstract: bool
    sector: str
    score: float
    score_breakdown: dict[str, float]
    missing_evidence: list[str]
    degraded_sources: list[str]
    deep_checked: bool
    enrichment_requested: bool
    evidence_snapshot_types: list[str]
    why_it_made_the_list: str
    main_risk: str
    methodology: dict[str, object]
    rank: NotRequired[int]
    candidate_tier: NotRequired[str]


def screen_stocks(context: PackContext) -> ArtifactDraft:
    rows, _symbols, _query, source_refs, parent_ids = snapshot_context(context)
    inputs = node_inputs(context)
    bundle_content, source_refs, parent_ids = _bundle_evidence(
        context, source_refs, parent_ids
    )
    universe = {
        str(row.get("symbol") or ""): dict(row)
        for row in parse_records(bundle_content.get("candidate_universe"))
        if row.get("symbol")
    }
    collection = dict(parse_section(bundle_content.get("collection")))
    enrichment_target_symbols = unique_strings(collection.get("enrichment_targets"))
    enrichment_types = unique_strings(collection.get("enrichment_snapshot_types"))
    grouped: dict[str, dict[str, dict[str, object]]] = {}
    for row in rows:
        if not row.get("symbol"):
            continue
        grouped.setdefault(str(row["symbol"]), {})[
            str(row.get("snapshot_type") or "unknown")
        ] = row
    requested_style = (
        str(inputs.get("screen_style") or inputs.get("screening_style") or "quality")
        .strip()
        .lower()
    )
    screen_style = (
        requested_style if requested_style in _SCREEN_STYLE_CRITERIA else "quality"
    )
    candidates = [
        _candidate(
            symbol,
            by_type,
            universe.get(symbol),
            screen_style,
            enrichment_types,
            enrichment_target_symbols,
        )
        for symbol, by_type in grouped.items()
    ]
    screened, watchlist, cycle = _rank_candidates(candidates, inputs)
    scorecard = _scorecard(
        candidates,
        screened,
        watchlist,
        cycle,
        enrichment_target_symbols,
        collection,
        screen_style,
        inputs,
    )
    return ArtifactDraft(
        artifact_type="screening_result",
        content={
            "screened_candidates": screened,
            "watchlist_candidates": watchlist,
            "enrichment_targets": enrichment_target_symbols,
            "scorecard": scorecard,
            "screening_notes": [
                "screening_strategy=domain_pack_policy",
                "missing evidence is retained as a data gap and is never neutralized",
                f"candidate_universe_source={collection.get('universe_source') or 'unknown'}",
                f"enrichment_targets={len(enrichment_target_symbols)}",
            ],
            "methodology": _screen_methodology(screen_style, requested_style),
        },
        source_refs=source_refs,
        parent_artifact_ids=parent_ids,
        confidence=0.8 if rows else 0.0,
        risk_flags=["screening_requires_fresh_market_data"],
    )


def _facts(snapshot: Mapping[str, object] | None) -> Mapping[str, object]:
    return parse_section(snapshot.get("facts")) if snapshot is not None else {}


@dataclass(frozen=True)
class _MarketEvidence:
    snapshot: Mapping[str, object]
    overview: Mapping[str, object]
    spot: Mapping[str, object]
    universe: Mapping[str, object]
    fundamental: Mapping[str, object]
    notice: Mapping[str, object]

    def metric(self, field: str, label: str) -> float | None:
        value = self.overview.get(field)
        if value is None:
            value = (
                self.spot.get(field) or self.spot.get(label) or self.universe.get(field)
            )
        return parse_float_with_missing_zero(value)

    @property
    def sector(self) -> str:
        return str(
            self.overview.get("sector")
            or self.fundamental.get("sector")
            or self.snapshot.get("sector")
            or ""
        )


def _parse_market(
    by_type: dict[str, dict[str, object]], universe: dict[str, object] | None
) -> _MarketEvidence:
    snapshot = by_type.get("market")
    market = parse_section(_facts(snapshot).get("market_overview"))
    return _MarketEvidence(
        snapshot if snapshot is not None else {},
        market,
        parse_section(market.get("spot")),
        universe if universe is not None else {},
        parse_section(_facts(by_type.get("fundamental")).get("financial_abstract")),
        _facts(by_type.get("notice")),
    )


def _candidate(
    symbol: str,
    by_type: dict[str, dict[str, object]],
    universe: dict[str, object] | None,
    screen_style: str,
    enrichment_types: list[str],
    enrichment_target_symbols: list[str],
) -> _Candidate:
    view = _parse_market(by_type, universe)
    pct_change = view.metric("pct_change", "涨跌幅")
    amount = view.metric("amount", "成交额")
    notice_count = int(
        parse_float_with_missing_zero(view.notice.get("notice_count")) or 0
    )
    missing = [
        name for name in ("market", "fundamental", "notice") if not by_type.get(name)
    ]
    methodology = _candidate_methodology(
        screen_style=screen_style,
        market=view.overview,
        spot=view.spot,
        fundamental=view.fundamental,
        notice=view.notice,
        missing_evidence=missing,
    )
    breakdown = _score_components(
        amount,
        pct_change,
        view.fundamental,
        notice_count,
        enrichment_types,
        by_type,
        missing,
    )
    score = round(sum(breakdown.values()), 3)
    degraded_sources = [
        snapshot_type
        for snapshot_type, snapshot in by_type.items()
        if snapshot.get("degraded")
    ]
    deep_checked = bool(enrichment_types) and all(
        by_type.get(snapshot_type) and not by_type[snapshot_type].get("degraded")
        for snapshot_type in enrichment_types
    )
    available_types = sorted(by_type)
    return {
        "symbol": symbol,
        "name": str(view.universe.get("name") or view.snapshot.get("name") or symbol),
        "latest_price": view.metric("latest_price", "最新价"),
        "latest_pct_change": pct_change,
        "latest_amount": amount,
        "notice_count": notice_count,
        "has_financial_abstract": bool(view.fundamental),
        "sector": view.sector,
        "score": score,
        "score_breakdown": breakdown,
        "missing_evidence": missing,
        "degraded_sources": degraded_sources,
        "deep_checked": deep_checked,
        "enrichment_requested": symbol in enrichment_target_symbols,
        "evidence_snapshot_types": available_types,
        "why_it_made_the_list": (
            f"Ranked from {len(available_types)} provider-backed snapshot type(s): "
            + ", ".join(available_types)
            + "."
        ),
        "main_risk": (
            "; ".join(
                [
                    *(f"missing evidence: {item}" for item in missing),
                    *(f"degraded source: {item}" for item in degraded_sources),
                ]
            )
            or "Requires professional review before acting."
        ),
        "methodology": methodology,
    }


def _score_components(
    amount: float | None,
    pct_change: float | None,
    fundamental: Mapping[str, object],
    notice_count: int,
    enrichment_types: list[str],
    by_type: dict[str, dict[str, object]],
    missing: list[str],
) -> dict[str, float]:
    return {
        "liquidity": min((amount or 0.0) / 1_000_000_000, 1.0),
        "momentum": max(min((pct_change or 0.0) / 10.0, 1.0), -1.0),
        "fundamental": 1.0 if fundamental else 0.0,
        "notice": min(notice_count * 0.1, 0.5),
        "enrichment_coverage": round(
            0.05
            * sum(
                1
                for snapshot_type in enrichment_types
                if by_type.get(snapshot_type)
                and not by_type[snapshot_type].get("degraded")
            ),
            3,
        ),
        "evidence_penalty": -0.75 * len(missing),
    }


def _rank_candidates(
    candidates: list[_Candidate], inputs: Mapping[str, object]
) -> tuple[list[_Candidate], list[_Candidate], str]:
    candidates.sort(
        key=lambda item: (item["score"], item.get("latest_amount") or 0.0), reverse=True
    )
    cycle = required_investment_cycle(inputs)
    cycle_min_score = {"short_term": 0.0, "mid_term": 0.0, "long_term": 0.15}[cycle]
    min_score = parse_float_with_missing_zero(inputs.get("min_score"))
    min_score = cycle_min_score if min_score is None else min_score
    top_k = max(integer_or_default(inputs.get("top_k"), 5), 1)
    watchlist_top_k = max(integer_or_default(inputs.get("watchlist_top_k"), 2), 0)
    watchlist_min_score = parse_float_with_missing_zero(
        inputs.get("watchlist_min_score")
    )
    watchlist_min_score = (
        min_score - 0.75 if watchlist_min_score is None else watchlist_min_score
    )
    screened = [item for item in candidates if item["score"] >= min_score][:top_k]
    watchlist = [
        item
        for item in candidates
        if item not in screened and item["score"] >= watchlist_min_score
    ][:watchlist_top_k]
    for rank, item in enumerate(candidates, start=1):
        item["rank"] = rank
    for item in screened:
        item["candidate_tier"] = "core"
    for item in watchlist:
        item["candidate_tier"] = "watchlist"
    return screened, watchlist, cycle


def _scorecard(
    candidates: list[_Candidate],
    screened: list[_Candidate],
    watchlist: list[_Candidate],
    cycle: str,
    enrichment_target_symbols: list[str],
    collection: Mapping[str, object],
    screen_style: str,
    inputs: Mapping[str, object],
) -> dict[str, object]:
    return {
        "investment_cycle": cycle,
        "investment_cycle_assumption": "explicit",
        "candidate_count": len(candidates),
        "eligible_candidate_count": len(screened),
        "top_candidate_count": len(screened),
        "watchlist_candidate_count": len(watchlist),
        "deep_checked_count": sum(1 for item in screened if item["deep_checked"]),
        "watchlist_deep_checked_count": sum(
            1 for item in watchlist if item["deep_checked"]
        ),
        "enrichment_target_count": len(enrichment_target_symbols),
        "candidate_universe_source": collection.get("universe_source"),
        "requested_snapshot_types": parse_values(
            collection.get("requested_snapshot_types")
        ),
        "collected_snapshot_types": parse_values(
            collection.get("collected_snapshot_types")
        ),
        "preferred_methodology": str(inputs.get("prefer_methodology") or "comps"),
        "screening_strategy": {
            "methodology_source": "intent_input"
            if inputs.get("prefer_methodology")
            else "domain_pack_policy",
            "investment_cycle": cycle,
            "screen_style": screen_style,
        },
        "summary": f"Screened {len(candidates)} candidates; {len(screened)} eligible.",
    }


def _candidate_methodology(
    *,
    screen_style: str,
    market: Mapping[str, object],
    spot: Mapping[str, object],
    fundamental: Mapping[str, object],
    notice: Mapping[str, object],
    missing_evidence: list[str],
) -> dict[str, object]:
    values = {
        "amount": market.get("amount") or spot.get("amount"),
        "pct_change": market.get("pct_change") or spot.get("pct_change"),
        "notice_count": notice.get("notice_count"),
        "financial_abstract": fundamental,
        **{str(key): value for key, value in market.items()},
        **{str(key): value for key, value in fundamental.items()},
    }
    criteria = []
    for criterion_id, label, field_names in _SCREEN_STYLE_CRITERIA[screen_style]:
        matched = next(
            (
                field_name
                for field_name in field_names
                if _has_reported_value(values.get(field_name))
            ),
            None,
        )
        criteria.append(
            {
                "id": criterion_id,
                "label": label,
                "status": "pass" if matched else "missing",
                "source_field": matched,
            }
        )
    criteria.append(
        {
            "id": "evidence_completeness",
            "label": "market, fundamental, and disclosure coverage",
            "status": "pass" if not missing_evidence else "fail",
            "source_field": None if missing_evidence else "artifact_bundle",
        }
    )
    evaluated = [item for item in criteria if item["status"] != "missing"]
    passed = [item for item in evaluated if item["status"] == "pass"]
    return {
        "screen_style": screen_style,
        "criteria": criteria,
        "evaluated_criterion_count": len(evaluated),
        "passed_criterion_count": len(passed),
        "pass_rate": round(len(passed) / len(evaluated), 3) if evaluated else None,
        "data_gaps": [item["id"] for item in criteria if item["status"] == "missing"],
    }


def _has_reported_value(value: object) -> bool:
    return value not in (None, "", [], {})


def research_sector(context: PackContext) -> ArtifactDraft:
    rows, _symbols, query, source_refs, parent_ids = snapshot_context(context)
    content, source_refs, parent_ids = _bundle_evidence(
        context, source_refs, parent_ids
    )
    inputs = node_inputs(context)
    sector_rows = [row for row in rows if row.get("snapshot_type") == "sector"]
    policy_rows = [row for row in rows if row.get("snapshot_type") == "policy"]
    usable_rows = [row for row in rows if snapshot_quality(row) != "data_gap"]
    usable_sector_rows = [
        row for row in sector_rows if snapshot_quality(row) != "data_gap"
    ]
    usable_policy_rows = [
        row for row in policy_rows if snapshot_quality(row) != "data_gap"
    ]
    sector_snapshot = sector_rows[0] if sector_rows else {}
    facts = parse_section(sector_snapshot.get("facts"))
    sector = (
        inputs.get("sector")
        or content.get("sector")
        or sector_snapshot.get("sector")
        or facts.get("sector")
        or content.get("query")
        or query
    )
    theme = content.get("theme") or sector_snapshot.get("theme") or facts.get("theme")
    related = [row for row in usable_rows if row not in usable_sector_rows]
    constituents = [
        dict(row)
        for row in parse_records(
            facts.get("constituent_breadth_source") or facts.get("top_constituents")
        )
    ]
    sector_heatmap = _sector_heatmap(
        sector=sector,
        theme=theme,
        facts=facts,
        constituents=constituents,
        source_count=len(usable_rows),
        related_count=len(related),
    )
    include_policy = inputs.get("include_policy_snapshot") is not False
    risks = _sector_risks(bool(related), include_policy, bool(usable_policy_rows))
    return ArtifactDraft(
        artifact_type="sector_analysis",
        content={
            "sector": sector,
            "theme": theme,
            "findings": rows,
            "related_snapshots": related,
            "risks": risks,
            "source_count": len(usable_rows),
            "analysis_notes": [
                "sector_snapshot_present" if sector_rows else "missing_sector_snapshot",
                "policy_snapshot_requested"
                if include_policy
                else "policy_snapshot_not_requested",
                "policy_snapshot_present"
                if usable_policy_rows
                else "missing_policy_snapshot",
            ],
            "sector_heatmap": sector_heatmap,
            "constituents": constituents,
            "breadth": dict(parse_section(facts.get("breadth"))),
            "relative_strength": dict(parse_section(facts.get("relative_strength"))),
            "signal_scorecard": dict(parse_section(facts.get("signal_scorecard"))),
            "catalysts": {
                "theme_news": parse_values(facts.get("theme_news")),
                "policy_signals": parse_values(facts.get("policy_signals")),
                "regulatory_signals": parse_values(facts.get("regulatory_signals")),
                "samples": parse_values(facts.get("catalyst_samples")),
            },
            "policy_snapshots": policy_rows,
        },
        source_refs=source_refs,
        parent_artifact_ids=parent_ids,
        confidence=0.8 if rows else 0.0,
        risk_flags=["sector_analysis_requires_source_refresh"],
    )


def _sector_heatmap(
    *,
    sector: object,
    theme: object,
    facts: Mapping[str, object],
    constituents: list[dict[str, object]],
    source_count: int,
    related_count: int,
) -> list[dict[str, object]]:
    rows: list[dict[str, object]] = []
    latest_hist = parse_mapping(facts.get("latest_hist"))
    sector_change = parse_float_with_missing_zero(latest_hist.get("pct_change"))
    source_fact_score = parse_float_with_missing_zero(
        facts.get("research_heat")
        or facts.get("heat_score")
        or facts.get("evidence_coverage")
    )
    if sector:
        sector_row = {
            "name": str(sector),
            "score": source_fact_score
            if source_fact_score is not None
            else _normalized_change_score(sector_change),
            "score_basis": "source_fact"
            if source_fact_score is not None
            else "sector_latest_pct_change",
            "source_count": source_count,
            "related_snapshot_count": related_count,
            "theme": theme,
        }
        if source_fact_score is None:
            sector_row["raw_value"] = sector_change
        rows.append(sector_row)
    ranked = sorted(
        constituents,
        key=_change_sort_key,
        reverse=True,
    )
    for constituent in ranked[:6]:
        change = parse_float_with_missing_zero(constituent.get("pct_change"))
        rows.append(
            {
                "name": str(
                    constituent.get("name") or constituent.get("code") or "constituent"
                ),
                "symbol": str(
                    constituent.get("code") or constituent.get("symbol") or ""
                ),
                "score": _normalized_change_score(change),
                "raw_value": change,
                "score_basis": "constituent_latest_pct_change",
                "source_count": 1,
                "theme": theme,
            }
        )
    return rows


def _normalized_change_score(value: float | None) -> float:
    if value is None:
        return 50.0
    return round(max(0.0, min(100.0, 50.0 + value * 5.0)), 2)


def _change_sort_key(row: Mapping[str, object]) -> float:
    change = parse_float_with_missing_zero(row.get("pct_change"))
    return change if change is not None else -10_000.0


def compose_screening_report(context: PackContext) -> ArtifactDraft:
    screening = context.require_artifact("screening_result")
    candidates = parse_values(screening.content.get("screened_candidates"))
    watchlist = parse_values(screening.content.get("watchlist_candidates"))
    scorecard = dict(parse_section(screening.content.get("scorecard")))
    indexed = index_records(candidates)
    evidence = [
        {
            "evidence_id": f"screen-{index + 1}",
            "source_type": "screening_result",
            "title": f"{item.get('symbol') or 'candidate'} screening evidence",
            "summary": str(
                item.get("why_it_made_the_list")
                or "Candidate was ranked from available evidence."
            ),
            "confidence": screening.confidence,
            "metadata": {
                "score": item.get("score"),
                "missing_evidence": parse_values(item.get("missing_evidence")),
            },
        }
        for index, item in indexed.items()
    ]
    if candidates:
        conclusion = f"Screening produced {len(candidates)} core candidate(s) and {len(watchlist)} watchlist candidate(s)."
    else:
        conclusion = "No candidate met the evidence and scoring requirements for this screening universe."
    risks = [
        str(item.get("main_risk") or "Professional review is required before acting.")
        for item in indexed.values()
    ] or ["No eligible candidate was produced from the supplied universe."]
    return ArtifactDraft(
        artifact_type="research_report",
        content={
            "conclusion": conclusion,
            "evidence": evidence,
            "risk": risks,
            "follow_up": [
                "Refresh the candidate universe and verify material disclosures before acting."
            ],
            "delivery_type": "stock_screen",
            "candidates": [*candidates, *watchlist],
            "screening": screening.content,
            "scorecard": scorecard,
            "screening_scorecard": scorecard,
            "methodologies": [
                dict(parse_section(screening.content.get("methodology")))
            ],
        },
        source_refs=list(screening.source_refs),
        parent_artifact_ids=[screening.artifact_id],
        confidence=screening.confidence,
        risk_flags=["decision_support_only", "screening_requires_professional_review"],
    )


def compose_sector_report(context: PackContext) -> ArtifactDraft:
    analysis = context.require_artifact("sector_analysis")
    sector = str(analysis.content.get("sector") or "the requested sector")
    findings = parse_values(analysis.content.get("findings"))
    heatmap = parse_values(analysis.content.get("sector_heatmap"))
    indexed = index_records(findings)
    evidence = [report_evidence_item(item, index) for index, item in indexed.items()]
    return ArtifactDraft(
        artifact_type="research_report",
        content={
            "conclusion": _sector_pack_summary(
                sector=sector,
                analysis=analysis.content,
                findings=indexed.values(),
                finding_count=len(findings),
                heatmap=heatmap,
            ),
            "evidence": evidence,
            "risk": list(
                analysis.content.get("risks")
                or ["Sector evidence requires refresh before acting."]
            ),
            "follow_up": [
                "Review constituent, policy, and catalyst evidence before acting on the sector view."
            ],
            "delivery_type": "sector_research",
            "sector_analysis": analysis.content,
            "sector_heatmap": heatmap,
        },
        source_refs=list(analysis.source_refs),
        parent_artifact_ids=[analysis.artifact_id],
        confidence=analysis.confidence,
        risk_flags=[
            "decision_support_only",
            "sector_analysis_requires_professional_review",
        ],
    )


def _sector_pack_summary(
    *,
    sector: str,
    analysis: Mapping[str, object],
    findings: Iterable[dict[str, object]],
    finding_count: int,
    heatmap: list[object],
) -> str:
    """Provide a factual Pack fallback when Main Agent synthesis is unavailable."""

    fragments: list[str] = []
    for row in parse_records(heatmap):
        name = str(row.get("name") or sector).strip()
        score = parse_float_with_missing_zero(row.get("score"))
        if score is not None:
            fragments.append(f"{name} 热力评分 {score:g}")

    breadth = parse_mapping(analysis.get("breadth"))
    if breadth:
        fragments.append(f"覆盖度字段 {len(breadth)} 项")

    relative_strength = parse_mapping(analysis.get("relative_strength"))
    if relative_strength:
        fragments.append(f"相对强弱字段 {len(relative_strength)} 项")

    catalysts = parse_mapping(analysis.get("catalysts"))
    policy_signal_count = sum(
        len(value)
        for key, value in catalysts.items()
        if key in {"policy_signals", "regulatory_signals"} and isinstance(value, list)
    )
    if policy_signal_count:
        fragments.append(f"政策或监管信号 {policy_signal_count} 条")

    degraded_count = sum(1 for item in findings if item.get("degraded"))
    if degraded_count:
        fragments.append(f"降级数据源 {degraded_count} 个")

    if not fragments:
        return f"{sector}：当前证据未形成可解释的板块信号，已保留 {finding_count} 条来源快照供复核。"
    return f"{sector}：" + "；".join(fragments) + "。"


def _bundle_evidence(
    context: PackContext, source_refs: list[dict[str, object]], parent_ids: list[str]
) -> tuple[dict[str, object], list[dict[str, object]], list[str]]:
    bundle = latest_artifact(context, "stock_snapshot_bundle")
    if bundle is None:
        return {}, source_refs, parent_ids
    content = dict(bundle.content)
    parent_ids = list(dict.fromkeys([*parent_ids, bundle.artifact_id]))
    source_refs = unique_source_refs([*source_refs, *bundle.source_refs])
    return content, source_refs, parent_ids


def _sector_risks(related: bool, include_policy: bool, has_policy: bool) -> list[str]:
    risks = ["Sector evidence may be incomplete or stale."]
    if not related:
        risks.append("No related sector or constituent snapshots were supplied.")
    if include_policy and not has_policy:
        risks.append("The requested policy snapshot was unavailable.")
    return risks


def _screen_methodology(screen_style: str, requested_style: str) -> dict[str, object]:
    return {
        "screen_style": screen_style,
        "requested_screen_style": requested_style,
        "criteria": [
            {"id": criterion_id, "label": label}
            for criterion_id, label, _fields in _SCREEN_STYLE_CRITERIA[screen_style]
        ],
    }
