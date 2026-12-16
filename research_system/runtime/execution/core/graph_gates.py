"""Evaluate report and method gates against active artifacts."""

from __future__ import annotations

from collections.abc import Mapping

from research_system.runtime.event_store import (
    record_runtime_failure,
)
from research_system.runtime.execution.core.execution_context import (
    GateEvaluationContext,
)
from research_system.runtime.execution.core.graph_approvals import GovernedGraph
from research_system.schemas.artifacts import (
    ArtifactRecord,
)
from research_system.schemas.domain_pack import (
    QualityGateDefinition,
    ReportContractDefinition,
)
from research_system.schemas.execution_runtime import (
    ExecutionRunSnapshot,
    GateEvaluation,
)
from research_system.schemas.governance import GateEvaluationResult


def evaluate_gates(
    runner: GovernedGraph, snapshot: ExecutionRunSnapshot
) -> list[GateEvaluation]:
    manifest = runner.registry.get(
        snapshot.graph.domain_id,
        version=runner._graph_domain_version(snapshot),
    )
    evaluations: list[GateEvaluation] = []
    gates = {gate.gate_id: gate for gate in manifest.quality_gates}
    required_types = set(snapshot.graph.metadata.get("required_artifact_types") or ())
    for contract in manifest.report_contracts:
        if required_types and contract.artifact_type not in required_types:
            continue
        if (
            not required_types
            and not (
                set(contract.required_gate_ids)
                & set(snapshot.graph.governance.required_gate_ids)
            )
            and not runner.board.list_artifacts(
                run_id=snapshot.run_id,
                artifact_type=contract.artifact_type,
                status="active",
            )
        ):
            continue
        artifacts = runner.board.list_artifacts(
            run_id=snapshot.run_id,
            artifact_type=contract.artifact_type,
            status="active",
        )
        if not artifacts:
            evaluations.extend(
                GateEvaluation(
                    gate_id=gate_id,
                    artifact_id="missing",
                    verdict="fail",
                    reason=f"缺少必需交付物：{contract.artifact_type}",
                    blocking=True,
                )
                for gate_id in contract.required_gate_ids
                or [f"{contract.contract_id}.present"]
            )
            continue
        _assess_report(runner, snapshot, contract, gates, artifacts, evaluations)
    required = set(snapshot.graph.governance.required_gate_ids)
    evaluated = {item.gate_id for item in evaluations}
    # Method contracts can require gates for artifacts that are not wrapped
    # in a ReportContract (for example a DCF-only request). Evaluate those
    # gates directly against their declared artifact type.
    _assess_methods(runner, snapshot, gates, required - evaluated, evaluations)
    evaluated = {item.gate_id for item in evaluations}
    evaluations.extend(
        GateEvaluation(
            gate_id=gate_id,
            artifact_id="missing",
            verdict="fail",
            reason="必需的治理门禁尚未完成评估。",
            blocking=True,
        )
        for gate_id in sorted(required - evaluated)
    )
    return evaluations


def _run_gate_evaluator(
    runner: GovernedGraph,
    *,
    snapshot: ExecutionRunSnapshot,
    gate: QualityGateDefinition,
    artifact: ArtifactRecord,
    artifacts: list[ArtifactRecord],
) -> GateEvaluationResult:
    """Run the Pack evaluator and fail closed when its contract is broken."""

    capability = str(gate.evaluator_capability or "").strip()
    try:
        injected_reason = runner._consume_failure_injection("gate", gate.gate_id)
        if injected_reason:
            runner._emit(
                "gate_evaluator_injected_failure",
                gate_id=gate.gate_id,
                evaluator=capability,
                artifact_id=artifact.artifact_id,
                reason=injected_reason,
            )
            return GateEvaluationResult(
                verdict="fail",
                reason=f"已注入质量门禁失败：{injected_reason}",
                evidence_refs=list(artifact.source_refs),
            )
        evaluator = runner.registry.resolve_executor(
            domain_id=snapshot.graph.domain_id,
            capability=capability,
            version=runner._graph_domain_version(snapshot),
        )
        raw = evaluator(
            GateEvaluationContext(
                run_id=snapshot.run_id,
                thread_id=snapshot.thread_id,
                request_id=snapshot.request_id,
                graph=snapshot.graph,
                artifact=artifact,
                artifacts=tuple(artifacts),
                artifact_board=runner.board,
                config=dict(gate.config),
            )
        )
        result = GateEvaluationResult.model_validate(raw)
        runner._emit(
            "gate_evaluator_completed",
            gate_id=gate.gate_id,
            evaluator=capability,
            artifact_id=artifact.artifact_id,
            verdict=result.verdict,
            evidence_refs=result.evidence_refs,
        )
    except Exception as exc:  # noqa: BLE001 - A failing pack evaluator must leave this gate closed for review.
        record_runtime_failure("graph.gate_evaluator", exc)
        runner._emit(
            "gate_evaluator_failed",
            gate_id=gate.gate_id,
            evaluator=capability,
            artifact_id=artifact.artifact_id,
            error=f"{exc.__class__.__name__}: {exc}",
        )
        return GateEvaluationResult(
            verdict="needs_review",
            reason="质量门禁评估器执行失败，已按不通过处理。",
        )
    else:
        return result


def _assess_report(
    runner: GovernedGraph,
    snapshot: ExecutionRunSnapshot,
    contract: ReportContractDefinition,
    gates: Mapping[str, QualityGateDefinition],
    artifacts: list[ArtifactRecord],
    evaluations: list[GateEvaluation],
) -> None:
    for artifact in artifacts:
        missing_sections = [
            section
            for section in contract.required_sections
            if section not in artifact.content
        ]
        for gate_id in contract.required_gate_ids:
            gate = gates[gate_id]
            reasons: list[str] = []
            if missing_sections:
                reasons.append(f"缺少章节：{','.join(missing_sections)}")
            if contract.required_source_refs and not artifact.source_refs:
                reasons.append("缺少来源引用")
            if artifact.status in {"needs_review", "rejected"}:
                reasons.append(f"artifact 状态为 {artifact.status}")
            evaluator_result = None
            if not reasons and gate.evaluator_capability:
                evaluator_result = _run_gate_evaluator(
                    runner,
                    snapshot=snapshot,
                    gate=gate,
                    artifact=artifact,
                    artifacts=artifacts,
                )
                if evaluator_result.verdict != "pass":
                    reasons.append(evaluator_result.reason)
            evaluations.append(
                GateEvaluation(
                    gate_id=gate_id,
                    artifact_id=artifact.artifact_id,
                    verdict="fail" if reasons else "pass",
                    reason=(
                        "; ".join(reasons)
                        or (evaluator_result.reason if evaluator_result else None)
                        or gate.description
                        or "质量门禁已通过"
                    ),
                    blocking=gate.blocking,
                    evidence_refs=(
                        list(evaluator_result.evidence_refs)
                        if evaluator_result is not None
                        else list(artifact.source_refs)
                    ),
                    score=(evaluator_result.score if evaluator_result else None),
                    evaluator=gate.evaluator_capability,
                )
            )


def _assess_methods(
    runner: GovernedGraph,
    snapshot: ExecutionRunSnapshot,
    gates: Mapping[str, QualityGateDefinition],
    remaining: set[str],
    evaluations: list[GateEvaluation],
) -> None:
    for gate_id in sorted(remaining):
        gate = gates.get(gate_id)
        if gate is None:
            evaluations.append(
                GateEvaluation(
                    gate_id=gate_id,
                    artifact_id="missing",
                    verdict="fail",
                    reason="Pack 未声明必需的质量门禁。",
                    blocking=True,
                )
            )
            continue
        artifacts = runner.board.list_artifacts(
            run_id=snapshot.run_id,
            artifact_type=gate.artifact_type,
            status="active",
        )
        if not artifacts:
            evaluations.append(
                GateEvaluation(
                    gate_id=gate_id,
                    artifact_id="missing",
                    verdict="fail",
                    reason=f"缺少质量门禁所需的 artifact：{gate.artifact_type}",
                    blocking=gate.blocking,
                )
            )
            continue
        for artifact in artifacts:
            evaluator_result = (
                _run_gate_evaluator(
                    runner,
                    snapshot=snapshot,
                    gate=gate,
                    artifact=artifact,
                    artifacts=artifacts,
                )
                if gate.evaluator_capability
                else None
            )
            reasons: list[str] = []
            if artifact.status in {"needs_review", "rejected"}:
                reasons.append(f"artifact 状态为 {artifact.status}")
            if evaluator_result is not None and evaluator_result.verdict != "pass":
                reasons.append(evaluator_result.reason)
            evaluations.append(
                GateEvaluation(
                    gate_id=gate_id,
                    artifact_id=artifact.artifact_id,
                    verdict="fail" if reasons else "pass",
                    reason="；".join(reasons)
                    or (
                        evaluator_result.reason
                        if evaluator_result
                        else gate.description or "质量门禁已通过"
                    ),
                    blocking=gate.blocking,
                    evidence_refs=(
                        list(evaluator_result.evidence_refs)
                        if evaluator_result is not None
                        else list(artifact.source_refs)
                    ),
                    score=evaluator_result.score
                    if evaluator_result is not None
                    else None,
                    evaluator=gate.evaluator_capability,
                )
            )
