from __future__ import annotations

from typing import TypedDict, cast

from domain_packs.finance_ashare.subagents.fund_methodology import build_fund_analysis
from domain_packs.finance_ashare.subagents.runtime_inputs import (
    PackContext,
    artifact_content,
    context_tool,
    node_inputs,
    parse_records,
    parse_section,
    parse_values,
    required_investment_cycle,
    unique_strings,
)
from research_system.adapters.vendors.akshare_utils import coerce_numeric
from research_system.common.records import parse_record
from research_system.runtime.execution.core.execution_context import (
    ExecutionNodeContext,
)
from research_system.schemas.artifacts import ArtifactDraft


class _FundQuery(TypedDict):
    query: str
    fund_codes: list[str]
    fund_category: str | None
    candidate_pool_size: int
    investment_cycle: str


def collect_fund_snapshot(context: PackContext) -> ArtifactDraft:
    query_artifact = context.require_artifact("normalized_query")
    inputs = node_inputs(context)
    arguments: _FundQuery = {
        "query": str(query_artifact.content.get("query") or ""),
        "fund_codes": unique_strings(
            query_artifact.content.get("fund_codes") or inputs.get("fund_codes")
        ),
        "fund_category": str(
            query_artifact.content.get("fund_category")
            or inputs.get("fund_category")
            or ""
        ).strip()
        or None,
        "candidate_pool_size": int(
            cast(int | float | str, inputs.get("candidate_pool_size") or 8)
        ),
        "investment_cycle": required_investment_cycle(inputs),
    }
    call_tool = context_tool(context)
    if call_tool is not None:
        tool_result = call_tool("fund_data_provider", dict(arguments))
        if tool_result.status != "completed":
            raise RuntimeError(tool_result.error or "fund_data_provider failed")
        if isinstance(context, ExecutionNodeContext):
            payload = dict(tool_result.output)
            governed_source_refs = list(tool_result.source_refs)
        else:
            # A standalone tool may return null output and references.
            payload = parse_record(tool_result.output)
            governed_source_refs = parse_values(tool_result.source_refs)
    else:
        from domain_packs.finance_ashare.skills.fund_snapshot.skill import (
            FundSnapshotSkill,
        )

        payload = FundSnapshotSkill().run(**arguments)
        governed_source_refs = []
    source_refs = [
        dict(row) for row in payload.pop("source_refs", []) if isinstance(row, dict)
    ]
    source_refs = governed_source_refs or source_refs
    quality_status = str(payload.get("quality_status") or "data_gap")
    return ArtifactDraft(
        artifact_type="fund_snapshot",
        content=payload,
        source_refs=source_refs,
        parent_artifact_ids=[query_artifact.artifact_id],
        confidence=0.8
        if quality_status == "available"
        else 0.45
        if payload.get("funds")
        else 0.0,
        risk_flags=cast(list[str], parse_values(payload.get("data_gap"))),
        metadata={"quality_status": quality_status},
    )


def analyze_funds(context: PackContext) -> ArtifactDraft:
    snapshot = context.require_artifact("fund_snapshot")
    content = build_fund_analysis(artifact_content(snapshot))
    quality_status = str(content.get("quality_status") or "data_gap")
    candidates = parse_records(content["candidates"])
    coverage = [
        float(cast(float, row.get("score_coverage") or 0.0)) for row in candidates
    ]
    confidence = round(sum(coverage) / len(coverage), 4) if coverage else 0.0
    return ArtifactDraft(
        artifact_type="fund_analysis",
        content=content,
        source_refs=list(snapshot.source_refs),
        parent_artifact_ids=[snapshot.artifact_id],
        confidence=confidence,
        risk_flags=cast(list[str], content["data_gap"]),
        metadata={
            "quality_status": quality_status,
            "methodology_version": content.get("methodology_version"),
        },
    )


def compose_fund_report(context: PackContext) -> ArtifactDraft:
    analysis = context.require_artifact("fund_analysis")
    content = artifact_content(analysis)
    analysis_mode = str(content.get("analysis_mode") or "comparison")
    candidates = [dict(row) for row in parse_records(content.get("candidates"))]
    recommendations = [
        dict(row) for row in parse_records(content.get("recommendations"))
    ]
    conclusion = _conclusion(analysis_mode, candidates, recommendations)
    provider_errors = [
        f"{row.get('stage')}: {row.get('error_type')}"
        for row in parse_records(content.get("provider_errors"))
    ]
    candidate_gaps = [
        str(gap)
        for candidate in candidates
        for gap in parse_values(candidate.get("data_gap"))
        if str(gap).strip()
    ]
    risks = [
        *parse_values(content.get("data_gap")),
        *candidate_gaps,
        *provider_errors,
        (
            "历史收益不代表未来表现；本次为单基金独立分析，不包含同类排名。"
            if analysis_mode == "single_fund"
            else "历史收益不代表未来表现；基金比较只在同类样本内有效。"
        ),
    ]
    evidence = [{key: row.get(key) for key in _FUND_EVIDENCE} for row in candidates]
    risk_flags = list(dict.fromkeys(str(item) for item in risks if str(item).strip()))
    return ArtifactDraft(
        artifact_type="research_report",
        content={
            "conclusion": conclusion,
            "evidence": evidence,
            "risk": risk_flags,
            "follow_up": [
                *(
                    ["补齐已标记的真实数据缺口后重新运行。"]
                    if content.get("data_gap") or candidate_gaps or provider_errors
                    else []
                ),
                "结合自身风险承受能力、持有期限和申赎规则做最终决策。",
            ],
            "fund_analysis": content,
            "quality_status": content.get("quality_status"),
        },
        source_refs=list(analysis.source_refs),
        parent_artifact_ids=[analysis.artifact_id],
        confidence=analysis.confidence,
        risk_flags=risk_flags,
        metadata={"quality_status": content.get("quality_status")},
    )


_FUND_EVIDENCE = (
    "fund_code",
    "fund_name",
    "comparison_group",
    "rank",
    "score",
    "score_coverage",
    "returns_pct",
    "risk",
    "holdings_period",
    "top10_concentration_pct",
    "asset_allocation",
    "asset_allocation_period",
    "bond_holdings",
    "target_fund_holdings",
    "target_fund_period",
    "target_fund_source_ref",
    "lookthrough_holdings",
    "lookthrough_period",
    "holdings_coverage",
    "benchmark_definition",
    "benchmark_performance",
    "manager_tenures",
    "scale_change",
    "data_gap",
)


def _conclusion(
    analysis_mode: str,
    candidates: list[dict[str, object]],
    recommendations: list[dict[str, object]],
) -> str:
    if analysis_mode == "single_fund" and candidates:
        candidate = candidates[0]
        metrics = dict(parse_section(candidate.get("metrics")))
        returns = dict(parse_section(candidate.get("returns_pct")))
        annualized_label = (
            "近三年年化收益"
            if coerce_numeric(returns.get("year_3")) is not None
            else "成立以来年化收益"
        )
        observed = []
        for label, key in (
            ("近一年收益", "return_1y"),
            (annualized_label, "return_3y_annualized"),
            ("近一年相对基准", "benchmark_excess_1y"),
            ("样本期最大回撤", "max_drawdown"),
            ("年化波动", "volatility"),
        ):
            value = coerce_numeric(metrics.get(key))
            if value is not None:
                observed.append(f"{label} {value:+.2f}%")
        metric_summary = "，".join(observed) or "已采集字段不足以形成风险收益摘要"
        conclusion = (
            f"已完成{candidate.get('fund_name')}（{candidate.get('fund_code')}）的单基金分析："
            f"{metric_summary}。本次不执行横向排名。"
        )
    elif recommendations:
        leaders = "、".join(
            f"{row.get('fund_name')}（{row.get('fund_code')}，{float(cast(float | str, row.get('score') or 0)):.1f}分）"
            for row in recommendations[:3]
        )
        conclusion = f"基于同类真实收益、benchmark 超额收益与风险数据，当前证据门槛内的优先候选为：{leaders}。"
    else:
        conclusion = "当前真实数据不足以形成可审计的基金优先候选，结果保留为数据缺口。"
    return conclusion
