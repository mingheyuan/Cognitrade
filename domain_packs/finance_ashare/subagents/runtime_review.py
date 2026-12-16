from __future__ import annotations

import re
from collections.abc import Iterable
from typing import TypedDict, cast

from domain_packs.finance_ashare.subagents.runtime_evidence import (
    snapshot_summary,
)
from domain_packs.finance_ashare.subagents.runtime_inputs import (
    STOCK_CODE_PATTERN,
    PackContext,
    artifact_confidence,
    index_records,
    node_inputs,
    parse_mapping,
    parse_records,
    parse_section,
    parse_values,
    unique_source_refs,
    unique_strings,
)
from research_system.runtime.core.artifact_board import ArtifactBoard
from research_system.runtime.execution.core.execution_context import (
    ExecutionNodeContext,
)
from research_system.schemas.artifacts import ArtifactDraft, ArtifactRecord

_SAFE_RUN_ID_PATTERN = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{0,127}$")


def review_thesis(context: PackContext) -> ArtifactDraft:
    evidence = context.require_artifact("evidence_set")
    inputs = node_inputs(context)
    items = parse_values(evidence.content.get("items"))
    review_target_run_id = str(inputs.get("review_target_run_id") or "").strip() or None
    target_artifacts = review_target_artifacts(context, review_target_run_id)
    target_findings = _target_findings(target_artifacts)
    indexed = index_records(items)
    current_findings = _current_evidence_findings(indexed)
    findings = [*target_findings, *current_findings]
    overall_verdict = _thesis_verdict(
        indexed.values(), bool(items), review_target_run_id, bool(target_artifacts)
    )
    strengths = [
        item
        for item in findings
        if str(item.get("verdict") or "").lower() in {"confirmed", "available"}
    ]
    weaknesses = [
        item
        for item in findings
        if str(item.get("verdict") or "").lower()
        in {"rejected", "degraded", "unverified"}
    ]
    source_refs = [*list(evidence.source_refs)]
    if review_target_run_id:
        source_refs.append({"type": "execution_run", "id": review_target_run_id})
    source_refs = unique_source_refs(source_refs)
    return ArtifactDraft(
        artifact_type="thesis_review",
        content={
            "verdict": overall_verdict,
            "overall_verdict": overall_verdict,
            "findings": findings,
            "strengths": strengths,
            "weaknesses": weaknesses
            or (
                ["No independently verified thesis evidence was supplied."]
                if not items
                else []
            ),
            "review_target_run_id": review_target_run_id,
            "review_target_artifact_ids": [
                artifact.artifact_id for artifact in target_artifacts
            ],
            "review_target_found": bool(target_artifacts),
            "target_thesis": target_findings,
            "evidence_comparison": {
                "target_artifact_count": len(target_artifacts),
                "fresh_evidence_count": len(items),
                "fresh_snapshot_types": _evidence_keys(
                    indexed.values(), "snapshot_type"
                ),
                "fresh_symbols": _evidence_keys(indexed.values(), "symbol"),
            },
            "follow_up": [
                "Refresh filings, valuation, and risk evidence before acting.",
                *(
                    [f"Review focus: {inputs['review_focus']}"]
                    if inputs.get("review_focus")
                    else []
                ),
            ],
        },
        source_refs=source_refs,
        parent_artifact_ids=[evidence.artifact_id],
        confidence=min(
            artifact_confidence(evidence.confidence), 0.85 if target_artifacts else 0.4
        ),
        risk_flags=[
            "decision_support_only",
            *(
                ["review_target_not_found"]
                if review_target_run_id and not target_artifacts
                else []
            ),
            *(["fresh_evidence_missing"] if not items else []),
        ],
    )


def _evidence_keys(items: Iterable[dict[str, object]], key: str) -> list[str]:
    return list(dict.fromkeys(str(item[key]) for item in items if item.get(key)))


def _thesis_verdict(
    items: Iterable[dict[str, object]],
    has_items: bool,
    review_target_run_id: str | None,
    has_target: bool,
) -> str:
    explicit_verdicts = [
        str(item.get("verdict") or "").lower()
        for item in items
        if str(item.get("verdict") or "").lower() in {"confirmed", "rejected"}
    ]
    if review_target_run_id and not has_target:
        overall_verdict = "target_not_found"
    elif not has_items:
        overall_verdict = "insufficient_fresh_evidence"
    elif explicit_verdicts and all(item == "confirmed" for item in explicit_verdicts):
        overall_verdict = "confirmed"
    elif explicit_verdicts and all(item == "rejected" for item in explicit_verdicts):
        overall_verdict = "rejected"
    else:
        overall_verdict = "inconclusive"
    return overall_verdict


def review_target_artifacts(
    context: PackContext, review_target_run_id: str | None
) -> list[ArtifactRecord]:
    # Standalone contexts can lack a run store and an active run ID.
    board = (
        context.artifact_board
        if isinstance(context, ExecutionNodeContext)
        else getattr(context, "artifact_board", None)
    )
    if (
        not review_target_run_id
        or not _SAFE_RUN_ID_PATTERN.fullmatch(review_target_run_id)
        or board is None
    ):
        return []
    current_run_id = (
        context.run_id
        if isinstance(context, ExecutionNodeContext)
        else str(getattr(context, "run_id", "") or "")
    )
    if review_target_run_id == current_run_id:
        return []
    target_path = (
        board.path.parent.parent / review_target_run_id / "artifact_board.jsonl"
    )
    if not target_path.is_file():
        return []
    return [
        artifact
        for artifact in ArtifactBoard(target_path).list_artifacts(thread_id=None)
        if artifact.status == "active"
        and artifact.artifact_type
        in {
            "research_report",
            "stock_snapshot_bundle",
            "evidence_set",
            "sector_analysis",
            "screening_result",
            "thesis_review",
        }
    ]


def target_symbols(artifacts: list[ArtifactRecord]) -> list[str]:
    symbols: list[str] = []
    for artifact in artifacts:
        content = artifact.content
        candidates = parse_values(content.get("symbols"))
        candidates.extend(
            row.get("symbol")
            for row in parse_records(content.get("snapshots") or content.get("items"))
        )
        for container in (content, parse_mapping(content.get("screening"))):
            for key in ("screened_candidates", "watchlist_candidates"):
                candidates.extend(
                    row.get("symbol") or row.get("code")
                    for row in parse_records(container.get(key))
                )
        for value in candidates:
            symbol = str(value or "").strip()
            if STOCK_CODE_PATTERN.fullmatch(symbol) and symbol not in symbols:
                symbols.append(symbol)
    return symbols


def _target_findings(artifacts: list[ArtifactRecord]) -> list[dict[str, object]]:
    findings: list[dict[str, object]] = []
    for artifact in artifacts:
        content = artifact.content
        summary = str(
            content.get("conclusion")
            or content.get("summary")
            or content.get("verdict")
            or "Prior run artifact available for review."
        )
        findings.append(
            {
                "claim": f"Prior {artifact.artifact_type}",
                "artifact_id": artifact.artifact_id,
                "artifact_type": artifact.artifact_type,
                "summary": summary,
                "verdict": "prior_claim",
            }
        )
    return findings


def _current_evidence_findings(
    items: dict[int, dict[str, object]],
) -> list[dict[str, object]]:
    findings: list[dict[str, object]] = []
    for index, item in items.items():
        explicit = str(item.get("verdict") or "").strip().lower()
        if explicit:
            findings.append(dict(item))
            continue
        snapshot_type = str(item.get("snapshot_type") or "evidence")
        symbol = str(item.get("symbol") or "target")
        facts = parse_mapping(item.get("facts"))
        findings.append(
            {
                "claim": f"Fresh {symbol} {snapshot_type} evidence",
                "artifact_type": snapshot_type,
                "summary": snapshot_summary(
                    symbol=symbol,
                    snapshot_type=snapshot_type,
                    facts=facts,
                    degraded=bool(item.get("degraded")),
                ),
                "verdict": "degraded" if item.get("degraded") else "available",
                "evidence_index": index,
            }
        )
    return findings


def compose_thesis_review_report(context: PackContext) -> ArtifactDraft:
    review = context.require_artifact("thesis_review")
    verdict = str(
        review.content.get("overall_verdict")
        or review.content.get("verdict")
        or "inconclusive"
    )
    findings = parse_values(review.content.get("findings"))
    evidence = [
        {
            "evidence_id": f"thesis-{index + 1}",
            "source_type": "thesis_review",
            "title": str(
                item.get("claim") or item.get("artifact_type") or "Thesis finding"
            ),
            "summary": str(
                item.get("summary") or item.get("verdict") or "Review finding"
            ),
            "confidence": review.confidence,
            "metadata": {"verdict": item.get("verdict")},
        }
        for index, item in enumerate(findings)
        if isinstance(item, dict)
    ]
    weaknesses = [
        str(
            item.get("summary")
            or item.get("claim")
            or item.get("verdict")
            or "Unresolved thesis weakness"
        )
        if isinstance(item, dict)
        else str(item)
        for item in parse_values(review.content.get("weaknesses"))
    ]
    return ArtifactDraft(
        artifact_type="research_report",
        content={
            "conclusion": f"Thesis review verdict: {verdict}.",
            "evidence": evidence,
            "risk": weaknesses or ["Independent evidence remains limited."],
            "follow_up": parse_values(review.content.get("follow_up")),
            "delivery_type": "review_thesis",
            "thesis_review": review.content,
            "review_summary": {
                "overall_verdict": verdict,
                "review_target_run_id": review.content.get("review_target_run_id"),
                "review_target_found": review.content.get("review_target_found"),
                "target_artifact_count": len(
                    parse_values(review.content.get("review_target_artifact_ids"))
                ),
                "fresh_evidence_count": dict(
                    parse_section(review.content.get("evidence_comparison"))
                ).get("fresh_evidence_count"),
            },
        },
        source_refs=list(review.source_refs),
        parent_artifact_ids=[review.artifact_id],
        confidence=review.confidence,
        risk_flags=["decision_support_only", "thesis_requires_professional_review"],
    )


def collect_distillation_sources(context: PackContext) -> ArtifactDraft:
    query = context.require_artifact("normalized_query")
    inputs = node_inputs(context)
    raw_records = (
        inputs.get("source_records")
        or inputs.get("records")
        or inputs.get("statuses")
        or inputs.get("items")
    )
    if not raw_records:
        raw_records = []
    elif isinstance(raw_records, dict):
        raw_records = [raw_records]
    records = []
    source_refs = []
    for index, raw in enumerate(cast(Iterable[object], raw_records)):
        row = dict(raw) if isinstance(raw, dict) else {"text": str(raw)}
        record_id = str(row.get("record_id") or row.get("id") or f"record-{index + 1}")
        text = str(
            row.get("text") or row.get("content") or row.get("body") or ""
        ).strip()
        if not text:
            continue
        author = str(row.get("author") or row.get("user_name") or "").strip() or None
        published_at = (
            str(row.get("published_at") or row.get("created_at") or "").strip() or None
        )
        records.append(
            {
                "record_id": record_id,
                "text": text,
                "author": author,
                "published_at": published_at,
                "tags": unique_strings(row.get("tags")),
                "dimensions": unique_strings(row.get("dimensions")),
            }
        )
        source_refs.append({"type": "source_record", "id": record_id})
    if not records and query.content.get("query"):
        records.append(
            {
                "record_id": "request-query",
                "text": str(query.content["query"]),
                "author": None,
                "published_at": None,
                "tags": [],
                "dimensions": [],
            }
        )
        source_refs.append({"type": "user_request", "id": query.artifact_id})
    return ArtifactDraft(
        artifact_type="source_record_set",
        content={"query": str(query.content.get("query") or ""), "records": records},
        source_refs=source_refs,
        parent_artifact_ids=[query.artifact_id],
        confidence=1.0 if raw_records else 0.6,
        risk_flags=[] if raw_records else ["source_records_missing"],
    )


class _Dimension(TypedDict):
    dimension_name: str
    category: str
    claim: str
    source_record_ids: list[str]
    confidence: float
    attribution: object


def distill_kol_logic(context: PackContext) -> ArtifactDraft:
    source_set = context.require_artifact("source_record_set")
    records = parse_values(source_set.content.get("records"))
    dimensions: list[_Dimension] = []
    for record in parse_records(records):
        text = str(record.get("text") or "").strip()
        labels = parse_values(record.get("dimensions") or record.get("tags"))
        label = str(labels[0] if labels else "investment_logic")
        dimensions.append(
            {
                "dimension_name": label,
                "category": "finance_research",
                "claim": text,
                "source_record_ids": [str(record.get("record_id") or "unknown")],
                "confidence": 0.75 if labels else 0.6,
                "attribution": record.get("author"),
            }
        )
    major_risks = []
    if not records:
        major_risks.append("no_source_records")
    if any(not item.get("attribution") for item in dimensions):
        major_risks.append("missing_attribution")
    return ArtifactDraft(
        artifact_type="distillation_result",
        content={
            "dimensions": dimensions,
            "summary": {
                "source_record_count": len(records),
                "dimension_count": len(dimensions),
                "major_risks": major_risks,
                "method": "domain_pack_structured_distillation",
            },
        },
        source_refs=list(source_set.source_refs),
        parent_artifact_ids=[source_set.artifact_id],
        confidence=min((item["confidence"] for item in dimensions), default=0.0),
        risk_flags=major_risks,
    )


def review_distillation(context: PackContext) -> ArtifactDraft:
    distillation = context.require_artifact("distillation_result")
    dimensions = parse_values(distillation.content.get("dimensions"))
    findings = []
    for item in parse_records(dimensions):
        if not item.get("attribution"):
            findings.append(
                {
                    "finding_type": "missing_attribution",
                    "severity": "medium",
                    "dimension_name": item.get("dimension_name"),
                    "reason": "The distilled claim has no attributable author.",
                }
            )
        if float(cast(str | float, item.get("confidence") or 0.0)) < 0.7:
            findings.append(
                {
                    "finding_type": "low_confidence",
                    "severity": "medium",
                    "dimension_name": item.get("dimension_name"),
                    "reason": "The distilled claim requires stronger source evidence.",
                }
            )
    verdict = "accepted" if dimensions and not findings else "needs_review"
    return ArtifactDraft(
        artifact_type="distillation_review",
        content={
            "verdict": verdict,
            "findings": findings,
            "distillation": dict(distillation.content),
        },
        source_refs=list(distillation.source_refs),
        parent_artifact_ids=[distillation.artifact_id],
        confidence=distillation.confidence,
        risk_flags=[str(item["finding_type"]) for item in findings],
    )


def compose_distillation_report(context: PackContext) -> ArtifactDraft:
    review = context.require_artifact("distillation_review")
    distillation = dict(parse_section(review.content.get("distillation")))
    findings = parse_values(review.content.get("findings"))
    dimensions = parse_values(distillation.get("dimensions"))
    return ArtifactDraft(
        artifact_type="research_report",
        content={
            "conclusion": f"Distilled {len(dimensions)} investment-logic dimensions; review verdict: {review.content.get('verdict')}.",
            "evidence": dimensions,
            "risk": findings
            or [
                "Distilled logic remains decision support and requires source verification."
            ],
            "follow_up": [
                "Verify attribution and refresh the original source records before reuse."
            ],
        },
        source_refs=list(review.source_refs),
        parent_artifact_ids=[review.artifact_id],
        confidence=review.confidence,
        risk_flags=["decision_support_only", *list(review.risk_flags)],
    )
