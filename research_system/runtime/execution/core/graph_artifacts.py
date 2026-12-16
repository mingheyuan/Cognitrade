"""Resolve input pins, enforce output contracts, reserve budgets and commit lineage."""

from __future__ import annotations

import json
from collections.abc import Mapping
from typing import Any

import jsonschema

from research_system.runtime.execution.core.execution_context import (
    GraphExecutionError,
    GraphGovernanceError,
)
from research_system.runtime.execution.core.graph_approvals import GovernedGraph
from research_system.schemas.artifacts import (
    ArtifactDraft,
    ArtifactProducer,
    ArtifactRecord,
)
from research_system.schemas.execution_graph import (
    ArtifactPort,
    ExecutionNode,
)
from research_system.schemas.execution_runtime import (
    ExecutionRunSnapshot,
    NodeExecutionOutput,
)


def seed_artifacts(
    runner: GovernedGraph,
    snapshot: ExecutionRunSnapshot,
    drafts: list[ArtifactDraft],
) -> None:
    domain_version = runner._graph_domain_version(snapshot)
    declared = {
        item.artifact_type
        for item in runner.registry.get(
            snapshot.graph.domain_id,
            version=domain_version,
        ).artifact_types
    }
    for draft in drafts:
        if draft.artifact_type not in declared:
            raise GraphExecutionError(
                f"seed artifact is not declared by domain pack: {draft.artifact_type}"
            )
        try:
            jsonschema.validate(
                instance=draft.content,
                schema=runner.registry.artifact_schema(
                    domain_id=snapshot.graph.domain_id,
                    artifact_type=draft.artifact_type,
                    version=domain_version,
                ),
            )
        except jsonschema.ValidationError as exc:
            raise GraphExecutionError(
                f"seed artifact schema validation failed: {draft.artifact_type}:{exc.message}"
            ) from exc
        runner.board.add(
            ArtifactRecord(
                run_id=snapshot.run_id,
                thread_id=snapshot.thread_id,
                request_id=snapshot.request_id,
                user_id=snapshot.user_id,
                tenant_id=snapshot.tenant_id,
                artifact_type=draft.artifact_type,
                schema_version=draft.schema_version,
                producer=ArtifactProducer(
                    executor="user",
                    capability="task.intake",
                    domain_id=snapshot.graph.domain_id,
                ),
                content=draft.content,
                source_refs=(
                    draft.source_refs
                    or [{"type": "task_intake", "id": snapshot.request_id}]
                ),
                parent_artifact_ids=draft.parent_artifact_ids,
                confidence=draft.confidence,
                risk_flags=draft.risk_flags,
                status=draft.status,
                metadata=draft.metadata,
            )
        )


def select_input_artifacts(
    runner: GovernedGraph,
    snapshot: ExecutionRunSnapshot,
    node: ExecutionNode,
) -> list[ArtifactRecord]:
    selected: list[ArtifactRecord] = []
    for port in node.consumes:
        if node.input_artifact_ids:
            pinned_for_type = [
                artifact
                for artifact_id in node.input_artifact_ids
                for artifact in [runner.board.get(artifact_id)]
                if artifact is not None and artifact.artifact_type == port.artifact_type
            ]
            if pinned_for_type:
                # A same-type pin remains strict, including invalidation.
                candidates = [
                    artifact
                    for artifact in pinned_for_type
                    if artifact.status == "active"
                ]
            else:
                # IDs are shared by all ports on the node. An ID belonging
                # to an already-available optional input must not hide a
                # different port produced later by a dependency.
                candidates = runner.board.list_artifacts(
                    run_id=snapshot.run_id,
                    artifact_type=port.artifact_type,
                    status="active",
                )
        else:
            candidates = runner.board.list_artifacts(
                run_id=snapshot.run_id,
                artifact_type=port.artifact_type,
                status="active",
            )
        candidates = [
            artifact
            for artifact in candidates
            if _artifact_matches_selector(artifact, port.selector)
        ]
        producer_node_id = str(port.selector.get("producer_node_id") or "").strip()
        if producer_node_id:
            candidates = [
                artifact
                for artifact in candidates
                if artifact.producer.node_id == producer_node_id
            ]
        if not candidates and port.required:
            raise GraphExecutionError(
                f"node input contract is unsatisfied: {node.node_id}:{port.artifact_type}"
            )
        selected.extend(candidates if port.multiple else candidates[-1:])
    return list({artifact.artifact_id: artifact for artifact in selected}.values())


def _artifact_matches_selector(
    artifact: ArtifactRecord,
    selector: Mapping[str, Any] | None,
) -> bool:
    selector = dict(selector) if selector else {}
    content = artifact.content
    metadata = artifact.metadata
    for key, expected in selector.items():
        if key == "producer_node_id":
            continue
        if key == "dimensions":
            actual = str(
                content.get("snapshot_type")
                or content.get("dimension")
                or metadata.get("snapshot_type")
                or metadata.get("dimension")
                or ""
            )
            if actual not in {str(item) for item in (expected or ())}:
                return False
            continue
        if key == "quality_status":
            actual = str(
                content.get("quality_status") or metadata.get("quality_status") or ""
            )
            if actual not in {str(item) for item in (expected or ())}:
                return False
            continue
        field_value = content.get(key, metadata.get(key, ""))
        if str(field_value or "") != str(expected):
            return False
    return True


def evaluate_method_input_contract(
    runner: GovernedGraph,
    node: ExecutionNode,
    inputs: list[ArtifactRecord],
) -> dict[str, Any] | None:
    requirements = [
        item
        for item in list(node.metadata.get("method_input_requirements") or [])
        if isinstance(item, dict)
    ]
    if not requirements:
        return None
    missing_fields: list[str] = []
    quality_violations: list[str] = []
    checked_fields: list[str] = []
    for requirement in requirements:
        artifact_type = str(requirement.get("artifact_type") or "").strip()
        selector = dict(requirement.get("selector") or {})
        candidates = [
            artifact
            for artifact in inputs
            if (not artifact_type or artifact.artifact_type == artifact_type)
            and _artifact_matches_selector(artifact, selector)
        ]
        fields = [
            field
            for field in list(requirement.get("required_fields") or [])
            if isinstance(field, dict)
        ]
        if not candidates:
            missing_fields.extend(
                f"{artifact_type or 'artifact'}.{field.get('path') or 'required_field'}"
                for field in fields
                if bool(field.get("source_required", True))
            )
            continue
        allowed_quality = {
            str(item).strip().lower()
            for item in list(
                requirement.get("allowed_quality_statuses") or ["available"]
            )
        }
        for artifact in candidates:
            quality = _artifact_content_quality(artifact)
            if quality not in allowed_quality:
                quality_violations.append(f"{artifact.artifact_type}:{quality}")
        for field in fields:
            if not bool(field.get("source_required", True)):
                continue
            path = str(field.get("path") or "").strip()
            aliases = [
                str(item).strip()
                for item in list(field.get("aliases") or [])
                if str(item).strip()
            ]
            checked_fields.append(path)
            if not any(
                _field_present(artifact.content, candidate_path)
                for artifact in candidates
                for candidate_path in [path, *aliases]
            ):
                missing_fields.append(path)
    missing_fields = list(dict.fromkeys(item for item in missing_fields if item))
    quality_violations = list(
        dict.fromkeys(item for item in quality_violations if item)
    )
    status = "available"
    if missing_fields:
        status = "data_gap"
    elif quality_violations:
        status = "degraded"
    return {
        "status": status,
        "missing_fields": missing_fields,
        "quality_violations": quality_violations,
        "checked_fields": checked_fields,
    }


def _field_present(content: dict[str, Any], path: str) -> bool:
    current: Any = content
    for part in [item for item in str(path).split(".") if item]:
        if not isinstance(current, dict) or part not in current:
            return False
        current = current[part]
    return current is not None and current != "" and current != []


def _artifact_content_quality(artifact: ArtifactRecord) -> str:
    content = artifact.content
    declared = (
        str(
            content.get("quality_status")
            or artifact.metadata.get("quality_status")
            or "available"
        )
        .strip()
        .lower()
    )
    if declared in {"available", "degraded", "data_gap", "assumption_only"}:
        return declared
    if list(content.get("data_gap") or []):
        return "degraded"
    return "available"


def annotate_method_input_contract(
    output: NodeExecutionOutput,
    contract: Mapping[str, object],
) -> None:
    if contract.get("status") == "available":
        return
    for draft in output.artifacts:
        content = dict(draft.content)
        content["method_input_contract"] = dict(contract)
        current = str(content.get("quality_status") or "available").strip().lower()
        if contract.get("status") == "data_gap":
            content["quality_status"] = (
                "data_gap" if current == "available" else current
            )
        elif current == "available":
            content["quality_status"] = "degraded"
        draft.content = content
        draft.risk_flags = list(
            dict.fromkeys([*draft.risk_flags, "method_input_contract_gap"])
        )


def commit_outputs(
    runner: GovernedGraph,
    snapshot: ExecutionRunSnapshot,
    node: ExecutionNode,
    inputs: list[ArtifactRecord],
    output: NodeExecutionOutput,
) -> list[ArtifactRecord]:
    ports = {port.artifact_type: port for port in node.produces}
    counts: dict[str, int] = {}
    committed: list[ArtifactRecord] = []
    default_parents = [artifact.artifact_id for artifact in inputs]
    for draft in output.artifacts:
        port = ports.get(draft.artifact_type)
        validate_draft(runner, snapshot, node, draft, port, counts)
        committed.append(
            build_artifact(runner, snapshot, node, draft, inputs, default_parents)
        )
    missing = [
        port.artifact_type
        for port in node.produces
        if port.required and counts.get(port.artifact_type, 0) == 0
    ]
    if missing:
        raise GraphExecutionError(
            f"node did not satisfy output contract: {node.node_id}:{','.join(missing)}"
        )
    persisted = runner.board.add_many(committed)
    runner._emit(
        "artifact_committed",
        node_id=node.node_id,
        artifact_ids=[artifact.artifact_id for artifact in persisted],
        artifact_types=[artifact.artifact_type for artifact in persisted],
    )
    for artifact in persisted:
        summary = _artifact_progress_summary(artifact)
        if not summary:
            continue
        runner._emit(
            "agent_progress",
            node_id=node.node_id,
            actor=f"subagent:{node.node_id}",
            message=summary,
            artifact_id=artifact.artifact_id,
            artifact_type=artifact.artifact_type,
        )
    return persisted


def _artifact_progress_summary(artifact: ArtifactRecord) -> str:
    """Expose only authored artifact summaries, never model scratch reasoning."""

    content = artifact.content
    for key in (
        "summary",
        "conclusion",
        "analysis",
        "recommendation",
        "message",
    ):
        value = content.get(key)
        if isinstance(value, str) and value.strip():
            text = " ".join(value.split())
            return f"{artifact.artifact_type}: {text[:600]}"
    return ""


def reserve_output_budget(
    runner: GovernedGraph,
    snapshot: ExecutionRunSnapshot,
    node: ExecutionNode,
    output: NodeExecutionOutput,
) -> None:
    governance = snapshot.graph.governance
    with runner._lock:
        tokens = runner._reserved_tokens + output.usage.tokens
        cost = runner._reserved_cost + output.usage.cost
        if governance.token_budget is not None and tokens > governance.token_budget:
            raise GraphGovernanceError(f"token budget exceeded by node: {node.node_id}")
        if governance.cost_budget is not None and cost > governance.cost_budget:
            raise GraphGovernanceError(f"cost budget exceeded by node: {node.node_id}")
        runner._reserved_tokens = tokens
        runner._reserved_cost = cost


def authorize_tool_call(runner: GovernedGraph, snapshot: ExecutionRunSnapshot) -> bool:
    with runner._lock:
        limit = snapshot.graph.governance.max_tool_calls
        if snapshot.tool_call_count >= limit:
            runner._emit(
                "tool_call_budget_rejected",
                tool_call_count=snapshot.tool_call_count,
                max_tool_calls=limit,
            )
            return False
        snapshot.tool_call_count += 1
        return True


def release_output_budget(runner: GovernedGraph, output: NodeExecutionOutput) -> None:
    with runner._lock:
        runner._reserved_tokens = max(runner._reserved_tokens - output.usage.tokens, 0)
        runner._reserved_cost = max(runner._reserved_cost - output.usage.cost, 0.0)


def enforce_total_budget(runner: GovernedGraph, snapshot: ExecutionRunSnapshot) -> None:
    governance = snapshot.graph.governance
    if (
        governance.token_budget is not None
        and snapshot.usage.tokens > governance.token_budget
    ):
        raise GraphGovernanceError("token budget exceeded")
    if (
        governance.cost_budget is not None
        and snapshot.usage.cost > governance.cost_budget
    ):
        raise GraphGovernanceError("cost budget exceeded")


def validate_draft(
    runner: GovernedGraph,
    snapshot: ExecutionRunSnapshot,
    node: ExecutionNode,
    draft: ArtifactDraft,
    port: ArtifactPort | None,
    counts: dict[str, int],
) -> None:
    if port is None:
        raise GraphExecutionError(
            f"node emitted undeclared artifact: {node.node_id}:{draft.artifact_type}"
        )
    if draft.schema_version != port.schema_version:
        raise GraphExecutionError(
            f"artifact schema version mismatch: {node.node_id}:{draft.artifact_type}"
        )
    try:
        jsonschema.validate(
            instance=draft.content,
            schema=runner.registry.artifact_schema(
                domain_id=snapshot.graph.domain_id,
                artifact_type=draft.artifact_type,
                version=runner._node_domain_version(snapshot, node),
            ),
        )
    except jsonschema.ValidationError as exc:
        raise GraphExecutionError(
            f"artifact schema validation failed: {node.node_id}:{draft.artifact_type}:{exc.message}"
        ) from exc
    counts[draft.artifact_type] = counts.get(draft.artifact_type, 0) + 1
    if counts[draft.artifact_type] > 1 and not port.multiple:
        raise GraphExecutionError(
            f"node emitted multiple artifacts for a singular port: {node.node_id}:{draft.artifact_type}"
        )


def build_artifact(
    runner: GovernedGraph,
    snapshot: ExecutionRunSnapshot,
    node: ExecutionNode,
    draft: ArtifactDraft,
    inputs: list[ArtifactRecord],
    default_parents: list[str],
) -> ArtifactRecord:
    parents = draft.parent_artifact_ids or default_parents
    inherited_source_refs = list(
        {
            json.dumps(source_ref, sort_keys=True): source_ref
            for artifact in inputs
            for source_ref in artifact.source_refs
        }.values()
    )
    source_refs = draft.source_refs or inherited_source_refs
    if snapshot.graph.governance.require_source_refs and not source_refs:
        raise GraphGovernanceError(
            f"professional artifact has no provenance: {node.node_id}:{draft.artifact_type}"
        )
    if snapshot.graph.governance.require_confidence and draft.confidence is None:
        raise GraphGovernanceError(
            f"professional artifact has no confidence: {node.node_id}:{draft.artifact_type}"
        )
    previous = runner.board.list_artifacts(
        run_id=snapshot.run_id,
        artifact_type=draft.artifact_type,
        node_id=node.node_id,
        status="active",
        include_invalidated=True,
    )
    supersedes_artifact_id = draft.supersedes_artifact_id
    if supersedes_artifact_id is None and previous:
        supersedes_artifact_id = previous[-1].artifact_id

    return ArtifactRecord(
        run_id=snapshot.run_id,
        thread_id=snapshot.thread_id,
        request_id=snapshot.request_id,
        user_id=snapshot.user_id,
        tenant_id=snapshot.tenant_id,
        artifact_type=draft.artifact_type,
        schema_version=draft.schema_version,
        producer=ArtifactProducer(
            executor=str(node.executor),
            capability=str(node.capability),
            node_id=node.node_id,
            subagent_type=str(node.executor),
            domain_id=snapshot.graph.domain_id,
            responsibility_node_id=node.node_id,
        ),
        content=draft.content,
        source_refs=source_refs,
        parent_artifact_ids=parents,
        confidence=draft.confidence,
        risk_flags=draft.risk_flags,
        status=draft.status,
        supersedes_artifact_id=supersedes_artifact_id,
        metadata=draft.metadata,
    )
