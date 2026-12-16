"""Expand compounds and plan, validate and apply patches at frontier boundaries."""

from __future__ import annotations

from collections.abc import Callable
from typing import Literal

from research_system.runtime.core.main_agent_planner import MainAgentPlanRole
from research_system.runtime.execution.core.execution_context import (
    GraphExecutionError,
    GraphGovernanceError,
)
from research_system.runtime.execution.core.execution_graph import (
    affected_node_ids_for_patch,
    apply_execution_graph_patch,
)
from research_system.runtime.execution.core.graph_approvals import GovernedGraph
from research_system.runtime.execution.core.graph_events import (
    DynamicGraphPlanner,
    utc_now,
)
from research_system.runtime.planning.capability_planner import CapabilityDynamicPlanner
from research_system.schemas.core_runtime import PlanDecision
from research_system.schemas.execution_graph import (
    ExecutionGraph,
    ExecutionGraphPatch,
    ExecutionGraphPatchOperation,
    ExecutionNode,
)
from research_system.schemas.execution_runtime import (
    ExecutionRunSnapshot,
    GraphPatchImpact,
    NodeExecutionState,
)


def _compound_decision(
    planner: DynamicGraphPlanner | CapabilityDynamicPlanner,
) -> Callable[..., PlanDecision] | None:
    if type(planner) is MainAgentPlanRole:
        return planner.decide_expand_compound
    if type(planner) is CapabilityDynamicPlanner:
        return None
    # External pack planners may implement only the original patch method.
    return getattr(planner, "decide_expand_compound", None)


def expand_ready_compounds(
    runner: GovernedGraph, snapshot: ExecutionRunSnapshot
) -> ExecutionGraph:
    graph = snapshot.graph
    expandable = runner.scheduler.expandable_compounds(
        graph,
        completed_node_ids=runner._node_ids(snapshot, "completed"),
        skipped_node_ids=runner._node_ids(snapshot, "skipped"),
        failed_node_ids=runner._node_ids(snapshot, "failed"),
    )
    if not expandable:
        return graph
    if runner.dynamic_planner is None:
        raise GraphExecutionError(
            f"graph has lazy compounds but no dynamic planner: {expandable[0].node_id}"
        )
    _planner_omit = frozenset({"user_request", "snapshot", "evidence_set"})
    for compound in expandable:
        # Pack extensions may expose only the original expansion method.
        planner_method = _compound_decision(runner.dynamic_planner)
        planner_artifacts = runner.board.list_artifacts(
            run_id=snapshot.run_id,
            omit_content_types=_planner_omit,
        )
        decision_or_patch = (
            planner_method(
                graph=graph.model_copy(deep=True),
                compound=compound.model_copy(deep=True),
                artifacts=planner_artifacts,
            )
            if callable(planner_method)
            else runner.dynamic_planner.expand_compound(
                graph=graph.model_copy(deep=True),
                compound=compound.model_copy(deep=True),
                artifacts=planner_artifacts,
            )
        )
        decision, patch = _normalize_planner_decision(
            decision_or_patch,
            graph=graph,
        )
        runner._emit(
            "plan_decision",
            actor=decision.actor,
            decision=decision.model_dump(mode="json"),
        )
        _publish_plan(runner, decision, patch)
        if patch is None:
            _apply_non_patch_plan_decision(runner, snapshot, decision)
            return graph
        graph = _apply_planner_patch(
            runner,
            snapshot=snapshot,
            graph=graph,
            patch=patch,
            event_type="graph_compound_expanded",
        )
        runner._emit(
            "graph_compound_expansion_completed",
            node_id=compound.node_id,
            patch_id=patch.patch_id,
            revision=graph.revision,
        )
        runner._emit_main_agent_progress(
            phase="graph_expansion",
            current_action=(
                f"已展开 compound 节点 {compound.node_id}："
                + ", ".join(
                    f"{operation.op_type}:{operation.node.node_id if operation.node else operation.target_node_id}"
                    for operation in patch.operations
                )
            ),
            next_action="重新计算更新后的可执行前沿",
        )
    return graph


def apply_pending_patches(
    runner: GovernedGraph,
    snapshot: ExecutionRunSnapshot,
    graph: ExecutionGraph,
) -> ExecutionGraph:
    with runner._lock:
        patches = runner._patches[:]
        runner._patches.clear()
    for patch in patches:
        try:
            graph = _apply_planner_patch(
                runner,
                snapshot=snapshot,
                graph=graph,
                patch=patch,
                event_type="graph_patch_applied",
            )
        except (GraphExecutionError, GraphGovernanceError, ValueError) as exc:
            runner._emit(
                "graph_patch_rejected",
                patch_id=patch.patch_id,
                base_revision=patch.base_revision,
                reason=f"{exc.__class__.__name__}: {exc}",
                revision=graph.revision,
            )
            continue
        if patch.decision_type == "stop":
            for state in snapshot.node_states.values():
                if state.status in {"pending", "waiting"}:
                    runner._set_node_status(state, "skipped")
                    state.error = (
                        patch.termination_reason or "planner_stopped_execution"
                    )
                    state.completed_at = utc_now()
    return graph


def evaluate_frontier(
    runner: GovernedGraph,
    snapshot: ExecutionRunSnapshot,
    graph: ExecutionGraph,
    frontier: list[ExecutionNode],
) -> ExecutionGraph:
    planner: DynamicGraphPlanner | CapabilityDynamicPlanner | None = (
        runner.dynamic_planner
    )
    if planner is None:
        return graph
    # External planners can supply expansion alone or a frontier evaluator.
    evaluator = (
        planner.evaluate_frontier
        if type(planner) in (MainAgentPlanRole, CapabilityDynamicPlanner)
        else getattr(planner, "evaluate_frontier", None)
    )
    if evaluator is None:
        return graph
    planner_graph = graph.model_copy(deep=True)
    if snapshot.pending_control_requests:
        planner_graph.metadata["control_requests"] = [
            request.model_dump(mode="json")
            for request in snapshot.pending_control_requests
        ]
    decision_method: Callable[..., PlanDecision] | None
    if type(planner) is MainAgentPlanRole:
        decision_method = planner.decide_frontier
    elif type(planner) is CapabilityDynamicPlanner:
        decision_method = None
    else:
        decision_method = getattr(runner.dynamic_planner, "decide_frontier", None)
    planner_artifacts = runner.board.list_artifacts(
        run_id=snapshot.run_id,
        omit_content_types=frozenset({"user_request", "snapshot", "evidence_set"}),
    )
    decision_or_patch = (
        decision_method(
            graph=planner_graph,
            frontier=[node.model_copy(deep=True) for node in frontier],
            artifacts=planner_artifacts,
        )
        if callable(decision_method)
        else evaluator(
            graph=planner_graph,
            frontier=[node.model_copy(deep=True) for node in frontier],
            artifacts=planner_artifacts,
        )
    )
    if decision_or_patch is None:
        snapshot.pending_control_requests.clear()
        return graph
    decision, patch = _normalize_planner_decision(
        decision_or_patch,
        graph=graph,
    )
    runner._emit(
        "plan_decision",
        actor=decision.actor,
        decision=decision.model_dump(mode="json"),
        message=(
            f"PlanAgent {decision.action}: "
            f"{decision.reason or 'updated the execution frontier.'}"
        ),
    )
    _publish_plan(runner, decision, patch)
    if patch is None:
        _apply_non_patch_plan_decision(runner, snapshot, decision)
        snapshot.pending_control_requests.clear()
        return graph
    updated_graph = _apply_planner_patch(
        runner,
        snapshot=snapshot,
        graph=graph,
        patch=patch,
        event_type="graph_replan_applied",
    )
    snapshot.pending_control_requests.clear()
    return updated_graph


def _normalize_planner_decision(
    decision_or_patch: PlanDecision | ExecutionGraphPatch,
    *,
    graph: ExecutionGraph,
) -> tuple[PlanDecision, ExecutionGraphPatch | None]:
    patch: ExecutionGraphPatch | None
    if isinstance(decision_or_patch, ExecutionGraphPatch):
        patch = decision_or_patch
        action: Literal["continue", "replan", "stop", "retry"] = "continue"
        if patch.decision_type == "replan":
            action = "replan"
        elif patch.decision_type == "stop":
            action = "stop"
        elif any(operation.op_type == "rerun_from" for operation in patch.operations):
            action = "retry"
        return (
            PlanDecision(
                action=action,
                reason=(
                    patch.notes[-1]
                    if patch.notes
                    else "Planner updated the execution frontier."
                ),
                graph_patch=patch,
                confidence=patch.confidence,
            ),
            patch,
        )
    if not isinstance(decision_or_patch, PlanDecision):
        raise GraphGovernanceError(
            "planner must return PlanDecision or ExecutionGraphPatch"
        )
    patch = decision_or_patch.graph_patch
    if patch is None and decision_or_patch.action == "retry":
        operations = [
            ExecutionGraphPatchOperation(
                op_type="rerun_from",
                target_node_id=node_id,
                reason=decision_or_patch.reason,
            )
            for node_id in decision_or_patch.target_node_ids
        ]
        if operations:
            patch = ExecutionGraphPatch(
                base_revision=graph.revision,
                decision_type="continue",
                operations=operations,
                policy_source="hybrid",
                actor=decision_or_patch.actor,
                notes=[decision_or_patch.reason],
            )
    if patch is not None and patch.actor != decision_or_patch.actor:
        raise GraphGovernanceError(
            "PlanDecision patch actor does not match decision actor"
        )
    return decision_or_patch, patch


def _apply_non_patch_plan_decision(
    runner: GovernedGraph,
    snapshot: ExecutionRunSnapshot,
    decision: PlanDecision,
) -> None:
    if decision.action == "clarify":
        runner._set_run_status(snapshot, "paused")
        snapshot.clarification_question = decision.clarification_question
        snapshot.missing_fields = list(decision.missing_fields)
        runner._emit(
            "planner_clarification_requested",
            actor=decision.actor,
            question=decision.clarification_question,
            missing_fields=list(decision.missing_fields),
            decision_id=decision.decision_id,
        )
    elif decision.action == "wait_approval":
        runner._set_run_status(snapshot, "waiting_approval")
        runner._emit(
            "planner_waiting_approval",
            actor=decision.actor,
            approval_ids=list(decision.approval_ids),
            decision_id=decision.decision_id,
        )
    elif decision.action == "stop":
        for state in snapshot.node_states.values():
            if state.status in {"pending", "waiting"}:
                runner._set_node_status(state, "skipped")
                state.error = decision.reason
                state.completed_at = utc_now()
        runner._emit(
            "planner_stopped_execution",
            actor=decision.actor,
            reason=decision.reason,
            decision_id=decision.decision_id,
        )


def _apply_planner_patch(
    runner: GovernedGraph,
    *,
    snapshot: ExecutionRunSnapshot,
    graph: ExecutionGraph,
    patch: ExecutionGraphPatch,
    event_type: str,
) -> ExecutionGraph:
    if patch.actor != "main_agent.plan_agent":
        raise GraphGovernanceError(
            "only the Main Agent PlanAgent role may apply a graph patch"
        )
    if patch.patch_id in snapshot.applied_patch_ids:
        runner._emit(
            "graph_patch_duplicate_ignored",
            patch_id=patch.patch_id,
            revision=graph.revision,
        )
        return graph
    if len(snapshot.applied_patch_ids) >= graph.governance.max_graph_patches:
        raise GraphGovernanceError("maximum graph patch count exceeded")
    if patch.base_revision != graph.revision:
        raise GraphExecutionError(
            f"stale graph patch: {patch.base_revision}!={graph.revision}"
        )
    affected_node_ids = affected_node_ids_for_patch(graph, patch)
    invalidated_artifact_ids = affected_artifacts(
        runner, snapshot, graph, affected_node_ids
    )
    graph = apply_execution_graph_patch(graph, patch)
    graph = runner._prepare_approvals(
        graph,
        run_id=snapshot.run_id,
        user_id=snapshot.user_id,
        tenant_id=snapshot.tenant_id,
    )
    runner._validate_graph_governance(graph, run_id=snapshot.run_id)
    if runner._pending_approval_ids_for_graph(
        graph,
        snapshot.run_id,
        user_id=snapshot.user_id,
        tenant_id=snapshot.tenant_id,
    ):
        runner._set_run_status(snapshot, "waiting_approval")
    snapshot.applied_patch_ids.append(patch.patch_id)
    snapshot.invalidated_artifact_ids = list(
        dict.fromkeys(
            [*snapshot.invalidated_artifact_ids, *sorted(invalidated_artifact_ids)]
        )
    )
    runner.board.bind_invalidated_artifacts(snapshot.invalidated_artifact_ids)
    snapshot.patch_impacts.append(
        GraphPatchImpact(
            patch_id=patch.patch_id,
            revision=graph.revision,
            invalidated_node_ids=sorted(affected_node_ids),
            invalidated_artifact_ids=sorted(invalidated_artifact_ids),
            reason=(
                patch.notes[-1]
                if patch.notes
                else "Graph patch changed the execution frontier."
            ),
        )
    )
    _sync_node_states(runner, snapshot, graph)
    runner._emit(
        event_type,
        patch_id=patch.patch_id,
        revision=graph.revision,
        actor=patch.actor,
        invalidated_node_ids=sorted(affected_node_ids),
        invalidated_artifact_ids=sorted(invalidated_artifact_ids),
        graph=graph.model_dump(mode="json"),
    )
    return graph


def _sync_node_states(
    runner: GovernedGraph,
    snapshot: ExecutionRunSnapshot,
    graph: ExecutionGraph,
) -> None:
    graph_leaf_ids = {
        node.node_id for node in graph.nodes if node.node_kind == "subagent"
    }
    snapshot.node_states = {
        node_id: state
        for node_id, state in snapshot.node_states.items()
        if node_id in graph_leaf_ids
    }
    for node_id in graph_leaf_ids:
        graph_node = runner._node(graph, node_id)
        state = snapshot.node_states.setdefault(
            node_id,
            NodeExecutionState(node_id=node_id, status=graph_node.status),
        )
        if graph_node.status == "pending" and state.status in {
            "completed",
            "skipped",
            "failed",
            "cancelled",
        }:
            snapshot.node_states[node_id] = NodeExecutionState(node_id=node_id)
        elif graph_node.status != "pending" and state.status != graph_node.status:
            state.status = graph_node.status


def governed_frontier(
    runner: GovernedGraph,
    graph: ExecutionGraph,
    ready: list[ExecutionNode],
) -> list[ExecutionNode]:
    limit = graph.governance.max_concurrency
    unsafe = [node for node in ready if not node.parallel_safe]
    if unsafe:
        return [unsafe[0]]
    selected: list[ExecutionNode] = []
    counts: dict[str, int] = {}
    for node in ready:
        capability = str(node.capability)
        capability_limit = node.max_concurrency or limit
        if counts.get(capability, 0) >= capability_limit:
            continue
        selected.append(node)
        counts[capability] = counts.get(capability, 0) + 1
        if len(selected) >= limit:
            break
    return selected


def refresh_compound_statuses(
    runner: GovernedGraph, snapshot: ExecutionRunSnapshot
) -> None:
    children = runner.scheduler.children_by_parent(snapshot.graph)
    node_map = runner.scheduler.node_map(snapshot.graph)

    def depth(node: ExecutionNode) -> int:
        resolved = 0
        parent_id = node.parent_node_id
        while parent_id is not None:
            resolved += 1
            parent_id = node_map[parent_id].parent_node_id
        return resolved

    compounds = sorted(
        [node for node in snapshot.graph.nodes if node.node_kind == "compound"],
        key=depth,
        reverse=True,
    )
    for compound in compounds:
        child_nodes = [
            node_map[node_id] for node_id in children.get(compound.node_id, [])
        ]
        if not child_nodes:
            continue
        statuses = {node.status for node in child_nodes}
        if "running" in statuses:
            compound.status = "running"
        elif "failed" in statuses:
            compound.status = "failed"
        elif statuses.issubset({"completed", "skipped"}):
            compound.status = "completed"
        elif "waiting" in statuses:
            compound.status = "waiting"
        else:
            compound.status = "pending"


def _publish_plan(
    runner: GovernedGraph, decision: PlanDecision, patch: ExecutionGraphPatch | None
) -> None:
    runner._emit_main_agent_progress(
        phase="planner_decision",
        current_action=(
            f"PlanAgent 决策：{decision.action}"
            + (f"；{decision.reason}" if decision.reason else "")
        ),
        next_action=(
            "应用图补丁操作："
            + ", ".join(
                f"{operation.op_type}:{operation.node.node_id if operation.node else operation.target_node_id}"
                for operation in patch.operations
            )
            if patch is not None and patch.operations
            else "继续当前图前沿"
        ),
    )


def affected_artifacts(
    runner: GovernedGraph,
    snapshot: ExecutionRunSnapshot,
    graph: ExecutionGraph,
    affected_node_ids: set[str],
) -> set[str]:
    invalidated_artifact_ids = {
        artifact_id
        for node_id in affected_node_ids
        if (state := snapshot.node_states.get(node_id)) is not None
        for artifact_id in state.output_artifact_ids
    }
    invalidated_artifact_ids.update(
        artifact_id
        for node_id in affected_node_ids
        for artifact_id in runner._node(graph, node_id).output_artifact_ids
    )

    return invalidated_artifact_ids
