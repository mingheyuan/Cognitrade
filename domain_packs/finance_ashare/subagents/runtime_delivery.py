from __future__ import annotations

from collections.abc import Mapping, Sequence
from copy import deepcopy
from typing import NamedTuple, TypedDict, cast

from domain_packs.finance_ashare.subagents.runtime_inputs import (
    PackContext,
    artifact_content,
    parse_mapping,
    parse_records,
    parse_section,
    unique_source_refs,
)
from domain_packs.finance_ashare.subagents.uzi_portfolio_contract import (
    normalize_portfolio_holdings,
    result_ticker,
    result_ticker_identities,
    ticker_identity,
)
from research_system.schemas.artifacts import ArtifactDraft, ArtifactRecord


class _ComparisonFactor(TypedDict):
    symbol: str
    name: str
    overall_score: float | str | None
    verdict: object
    critical_count: int
    warning_count: int
    report_allowed: bool
    review_layers: dict[str, object]


class _Match(NamedTuple):
    holding: dict[str, object]
    analysis: dict[str, object] | None


def _issue_rows(
    results: Sequence[Mapping[str, object]], severity: str
) -> list[dict[str, object]]:
    return [
        issue
        for row in results
        for issue in parse_records(parse_section(row.get("self_review")).get("issues"))
        if issue.get("severity") == severity
    ]


def _loaded_warnings(results: Sequence[Mapping[str, object]]) -> int:
    return sum(
        int(
            cast(
                int | str,
                parse_section(row.get("self_review")).get("warning_count") or 0,
            )
        )
        for row in results
    )


def _aggregate_quality(allowed: bool, results: Sequence[Mapping[str, object]]) -> str:
    if not allowed:
        return "data_gap"
    return (
        "degraded"
        if any(row.get("quality_status") == "degraded" for row in results)
        else "available"
    )


def _analysis_evidence(analysis: ArtifactRecord) -> list[dict[str, object]]:
    return [
        {
            "artifact_id": analysis.artifact_id,
            "artifact_type": "uzi_native_analysis",
            "source_refs": list(analysis.source_refs),
        }
    ]


def _delivery_draft(
    analysis: ArtifactRecord,
    content: Mapping[str, object],
    report_content: dict[str, object],
    allowed: bool,
    source_refs: list[dict[str, object]],
    parent_ids: list[str],
) -> ArtifactDraft:
    return ArtifactDraft(
        artifact_type="research_report",
        content=report_content,
        source_refs=source_refs,
        parent_artifact_ids=parent_ids,
        confidence=analysis.confidence if allowed else 0.0,
        risk_flags=list(analysis.risk_flags),
        metadata={
            "quality_status": report_content["quality_status"],
            "methodology_version": content.get("methodology_version"),
            "source_commit": content.get("source_commit"),
            "report_allowed": allowed,
        },
    )


def uzi_review_layers(result: dict[str, object]) -> dict[str, object]:
    """Expose check ownership without reinterpreting legacy combined counts.

    Keep large roleplay execution payloads in the source analysis artifact. A
    delivery carries only the independently recorded check summaries.
    """
    review = parse_section(result.get("self_review"))
    layers: dict[str, object] = {}
    for key in (
        "native_python_review",
        "native_skill_completion",
        "execution_status",
        "frozen_input_safety",
    ):
        value = review.get(key)
        layers[key] = (
            deepcopy(
                {
                    name: item
                    for name, item in value.items()
                    if name not in {"roleplay", "qualitative_execution"}
                }
            )
            if isinstance(value, dict)
            else {"status": "not_recorded"}
        )
    dependencies = review.get("input_dependencies")
    if isinstance(dependencies, dict):
        # Exact requests stay in the source analysis artifact, not every panel.
        layers["input_dependencies"] = deepcopy(
            {
                name: value
                for name, value in dependencies.items()
                if name != "missing_requests"
            }
        )
    return layers


def _native_factor(row: dict[str, object]) -> dict[str, object]:
    synthesis = parse_section(row.get("synthesis"))
    review = parse_section(row.get("self_review"))
    return {
        "symbol": row.get("symbol"),
        "overall_score": synthesis.get("overall_score"),
        "verdict": synthesis.get("verdict_label"),
        "critical_count": review.get("critical_count"),
        "warning_count": review.get("warning_count"),
        "review_layers": uzi_review_layers(row),
    }


def compose_uzi_native_delivery(context: PackContext) -> ArtifactDraft:
    analysis = context.require_artifact("uzi_native_analysis")
    content = artifact_content(analysis)
    results = parse_records(content.get("results"))
    first = results[0] if results else {}
    synthesis = dict(parse_section(first.get("synthesis")))
    review = dict(parse_section(first.get("self_review")))
    critical_issues = _issue_rows(results, "critical")
    warning_issues = _issue_rows(results, "warning")
    allowed = content.get("report_allowed") is True
    holding_context = dict(parse_section(content.get("holding_context")))
    conclusion = str(
        parse_section(synthesis.get("dashboard")).get("core_conclusion")
        or synthesis.get("verdict_label")
        or (
            "报告交付检查未通过，请分别查看原生自审、研究完成度与执行状态；HTML/PDF 已禁用。"
            if not allowed
            else "报告交付检查已通过；原生自审与研究完成度分别记录。"
        )
    )
    report_content: dict[str, object] = {
        "conclusion": conclusion,
        "assessment": {
            "status": "uzi_native_passed"
            if allowed
            else "uzi_native_quality_gate_blocked",
            "review_scope": "combined_delivery_gate",
            "summary": conclusion,
            "factors": [_native_factor(row) for row in results],
        },
        "evidence": _analysis_evidence(analysis),
        "risk": [
            str(row.get("issue") or "") for row in [*critical_issues, *warning_issues]
        ],
        "follow_up": [str(row.get("suggested_fix") or "") for row in critical_issues],
        "quality_status": (
            str(content.get("quality_status") or "degraded")
            if allowed
            else "quality_gate_blocked"
        ),
        "delivery_type": "uzi_native_3_9_4",
        "native_analysis_artifact_id": analysis.artifact_id,
        "report_allowed": allowed,
        "critical_count": int(content.get("critical_count") or 0),
        "warning_count": int(
            cast(
                int | str,
                content.get("warning_count") or review.get("warning_count") or 0,
            )
        ),
        "holding_context": holding_context or None,
    }
    return _delivery_draft(
        analysis,
        content,
        report_content,
        allowed,
        list(analysis.source_refs),
        [analysis.artifact_id],
    )


def _comparison_factor(row: dict[str, object]) -> _ComparisonFactor:
    synthesis = parse_section(row.get("synthesis"))
    review = parse_section(row.get("self_review"))
    return {
        "symbol": str(row.get("symbol") or ""),
        "name": str(synthesis.get("name") or ""),
        "overall_score": cast(float | str | None, synthesis.get("overall_score")),
        "verdict": synthesis.get("verdict_label"),
        "critical_count": int(cast(int | str, review.get("critical_count") or 0)),
        "warning_count": int(cast(int | str, review.get("warning_count") or 0)),
        "report_allowed": row.get("report_allowed") is True,
        "review_layers": uzi_review_layers(row),
    }


def _rank_comparison(
    factors: list[_ComparisonFactor], allowed: bool, loaded: int, requested: int
) -> tuple[list[_ComparisonFactor], str]:
    ranked = sorted(
        [row for row in factors if row.get("report_allowed") is True],
        key=lambda row: (
            row["overall_score"] is not None,
            float(row["overall_score"] or 0),
        ),
        reverse=True,
    )
    if allowed:
        conclusion = (
            "；".join(
                f"{row['name'] or row['symbol']}：{row['verdict'] or '未给出结论'}"
                + (
                    f"（{float(row['overall_score']):g} 分）"
                    if row["overall_score"] is not None
                    else ""
                )
                for row in ranked
            )
            or "UZI 比较研究已完成。"
        )
        if loaded < requested:
            conclusion += f"；成功载入 {loaded}/{requested} 个标的，其余标的已跳过。"
    else:
        conclusion = (
            f"仅成功载入 {loaded}/{requested} 个标的；UZI --versus 至少需要 2 个。"
        )
    return ranked, conclusion


def compose_stock_comparison_delivery(context: PackContext) -> ArtifactDraft:
    """Bind gate-passed analyses to the pinned UZI ``--versus`` renderer."""

    analysis = context.require_artifact("uzi_native_analysis")
    content = artifact_content(analysis)
    results = parse_records(content.get("results"))
    factors = [_comparison_factor(row) for row in results]
    critical_issues = _issue_rows(results, "critical")
    warning_issues = _issue_rows(results, "warning")
    successful_results = [row for row in results if row.get("report_allowed") is True]
    failed_results = [
        _uzi_aggregate_failed_result(row, holding=None)
        for row in results
        if row.get("report_allowed") is not True
    ]
    # Pinned UZI ``run_versus`` skips failed/cache-missing symbols and renders
    # as soon as at least two bundles remain.  Aggregate delivery therefore
    # gates the loaded subset, not every requested symbol.
    allowed = len(successful_results) >= 2
    loaded_warning_count = _loaded_warnings(successful_results)
    ranked, conclusion = _rank_comparison(
        factors, allowed, len(successful_results), len(results)
    )
    report_content: dict[str, object] = {
        "conclusion": conclusion,
        "assessment": {
            "status": "completed" if allowed else "insufficient_data",
            "review_scope": "combined_delivery_gate",
            "summary": conclusion,
            "factors": factors,
            "loaded": len(successful_results),
            "requested": len(results),
            "failed": failed_results,
        },
        "evidence": _analysis_evidence(analysis),
        "risk": [
            str(issue.get("message") or issue.get("issue") or "")
            for issue in [*critical_issues, *warning_issues]
            if str(issue.get("message") or issue.get("issue") or "").strip()
        ],
        "follow_up": [
            str(issue.get("suggested_fix") or "")
            for issue in critical_issues
            if str(issue.get("suggested_fix") or "").strip()
        ],
        "delivery_type": "uzi_versus_3_9_4",
        "quality_status": _aggregate_quality(allowed, successful_results),
        "native_analysis_artifact_id": analysis.artifact_id,
        "report_allowed": allowed,
        # Aggregate runners model unavailable constituents as ``failed`` rather
        # than leaking their self-review criticals into the successful subset.
        "critical_count": 0,
        "warning_count": loaded_warning_count,
        "comparison": {
            "ranked_results": ranked,
            "source_commit": content.get("source_commit"),
            "loaded": len(successful_results),
            "failed": failed_results,
        },
    }
    return _delivery_draft(
        analysis,
        content,
        report_content,
        allowed,
        list(analysis.source_refs),
        [analysis.artifact_id],
    )


def _match_holdings(
    holdings: list[dict[str, object]], results: list[dict[str, object]]
) -> tuple[list[_Match], set[int]]:
    matched: list[_Match] = []
    used_result_indexes: set[int] = set()
    for holding in holdings:
        holding_key = ticker_identity(holding.get("ticker") or holding.get("symbol"))
        match_index = next(
            (
                index
                for index, result in enumerate(results)
                if holding_key and holding_key in result_ticker_identities(result)
            ),
            None,
        )
        if match_index is None:
            matched.append(_Match(holding, None))
            continue
        used_result_indexes.add(match_index)
        result = results[match_index]
        resolved_ticker = result_ticker(result)
        if resolved_ticker:
            holding["resolved_ticker"] = resolved_ticker
        matched.append(_Match(holding, result))
    return matched, used_result_indexes


def _failed_holdings(matched: list[_Match]) -> list[dict[str, object]]:
    failed_results: list[dict[str, object]] = []
    for holding, result in matched:
        if result is None:
            failed_results.append(
                {
                    "ticker": str(holding.get("ticker") or holding.get("symbol") or ""),
                    "weight": holding.get("weight"),
                    "note": str(holding.get("note") or ""),
                    "reason": "analysis_result_missing",
                }
            )
        elif result.get("report_allowed") is not True:
            failed_results.append(_uzi_aggregate_failed_result(result, holding=holding))
    return failed_results


def _portfolio_factor(row: dict[str, object]) -> dict[str, object]:
    synthesis = parse_section(row.get("synthesis"))
    return {
        "symbol": row.get("symbol"),
        "overall_score": synthesis.get("overall_score"),
        "verdict": synthesis.get("verdict_label"),
        "report_allowed": row.get("report_allowed") is True,
        "review_layers": uzi_review_layers(row),
    }


def compose_uzi_portfolio_delivery(context: PackContext) -> ArtifactDraft:
    """Bind explicit holdings and native analyses to UZI ``--portfolio``."""

    query = context.require_artifact("normalized_query")
    analysis = context.require_artifact("uzi_native_analysis")
    content = artifact_content(analysis)
    query_content = artifact_content(query)
    results = parse_records(content.get("results"))
    holdings = normalize_portfolio_holdings(
        [dict(row) for row in parse_records(query_content.get("portfolio_holdings"))]
    )
    matched, used_result_indexes = _match_holdings(holdings, results)
    portfolio_results = [result for _holding, result in matched if result is not None]
    critical_issues = _issue_rows(portfolio_results, "critical")
    warning_issues = _issue_rows(portfolio_results, "warning")
    successful_results = [
        result for result in portfolio_results if result.get("report_allowed") is True
    ]
    failed_results = _failed_holdings(matched)
    # Pinned UZI ``run_portfolio`` emits a report whenever at least one
    # constituent bundle is available and records all other rows as failed.
    allowed = len(successful_results) >= 1
    loaded_warning_count = _loaded_warnings(successful_results)
    portfolio_name = (
        str(query_content.get("portfolio_name") or "UZI Portfolio").strip()
        or "UZI Portfolio"
    )
    conclusion = (
        f"{portfolio_name} 的 UZI 原生组合批量研究已完成；成功 {len(successful_results)}/{len(holdings) or len(results)}。"
        if allowed
        else f"{portfolio_name} 没有可用成分；UZI --portfolio 至少需要 1 个成功结果。"
    )
    report_content: dict[str, object] = {
        "conclusion": conclusion,
        "assessment": {
            "status": "completed" if allowed else "insufficient_data",
            "review_scope": "combined_delivery_gate",
            "summary": conclusion,
            "factors": [_portfolio_factor(row) for row in portfolio_results],
            "loaded": len(successful_results),
            "requested": len(holdings) or len(results),
            "failed": failed_results,
            "ignored_analysis_symbols": [
                result_ticker(result)
                for index, result in enumerate(results)
                if index not in used_result_indexes
            ],
        },
        "evidence": _analysis_evidence(analysis),
        "risk": [
            str(row.get("issue") or "") for row in [*critical_issues, *warning_issues]
        ],
        "follow_up": [str(row.get("suggested_fix") or "") for row in critical_issues],
        "delivery_type": "uzi_portfolio_3_9_4",
        "quality_status": _aggregate_quality(allowed, successful_results),
        "native_analysis_artifact_id": analysis.artifact_id,
        "report_allowed": allowed,
        "critical_count": 0,
        "warning_count": loaded_warning_count,
        "portfolio_name": portfolio_name,
        "portfolio_holdings": holdings,
        "research_profile": content.get("profile"),
        "school": content.get("school"),
    }
    return _delivery_draft(
        analysis,
        content,
        report_content,
        allowed,
        unique_source_refs([*query.source_refs, *analysis.source_refs]),
        [query.artifact_id, analysis.artifact_id],
    )


def _uzi_aggregate_failed_result(
    result: dict[str, object],
    *,
    holding: dict[str, object] | None,
) -> dict[str, object]:
    """Return the auditable failure row used by UZI aggregate runners."""

    raw = parse_mapping(result.get("raw"))
    review = parse_mapping(result.get("self_review"))
    issues = parse_records(review.get("issues"))
    requested = holding if holding is not None else {}
    first_issue = next(
        (
            str(row.get("issue") or row.get("message") or "").strip()
            for row in issues
            if str(row.get("issue") or row.get("message") or "").strip()
        ),
        "",
    )
    failed: dict[str, object] = {
        "ticker": str(
            requested.get("ticker")
            or requested.get("symbol")
            or raw.get("ticker")
            or result.get("symbol")
            or ""
        ),
        "critical_count": int(cast(int | str, review.get("critical_count") or 0)),
        "warning_count": int(cast(int | str, review.get("warning_count") or 0)),
        "reason": first_issue
        or str(result.get("computation_error") or "analysis_unavailable"),
        "review_layers": uzi_review_layers(result),
    }
    if holding is not None:
        failed["weight"] = holding.get("weight")
        failed["note"] = str(holding.get("note") or "")
    return failed
