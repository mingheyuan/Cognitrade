"""Advance graph frontiers and publish progress at durable safe points."""

from __future__ import annotations

from threading import Semaphore
from time import monotonic
from typing import Literal

from research_system.runtime.execution.core import (
    graph_artifacts,
    graph_gates,
    graph_nodes,
    graph_planning,
)
from research_system.runtime.execution.core.execution_context import (
    GraphCancelledError,
    GraphExecutionError,
)
from research_system.runtime.execution.core.graph_approvals import GovernedGraph
from research_system.runtime.execution.core.graph_events import (
    NodeOutcome,
    utc_now,
)
from research_system.schemas.execution_graph import (
    ExecutionGraph,
    ExecutionNode,
)
from research_system.schemas.execution_runtime import (
    ExecutionRunResult,
    ExecutionRunSnapshot,
    GateEvaluation,
)
from research_system.schemas.state_machine import (
    RUN_TERMINAL_STATUSES,
)


def check_admission(
    runner: GovernedGraph, snapshot: ExecutionRunSnapshot, resumed: bool
) -> ExecutionRunResult | None:
    if runner._rejected_approval_ids(snapshot):
        runner._mark_approval_rejection(snapshot)
        runner._persist(snapshot)
        return runner._result(snapshot)
    control_payload = runner._control()
    cancel_requested = runner._cancel_requested.is_set() or (
        isinstance(control_payload, dict)
        and bool(control_payload.get("cancel_requested"))
    )
    if snapshot.status == "waiting_approval" and cancel_requested:
        runner._set_run_status(snapshot, "cancelled")
        runner._persist(snapshot)
        runner._emit("graph_run_cancelled", reason="已请求取消运行。")
        return runner._result(snapshot)
    if snapshot.status == "waiting_approval" and (
        not resumed or runner._pending_approval_ids(snapshot)
    ):
        runner._persist(snapshot)
        runner._emit(
            "graph_run_waiting_approval",
            approval_ids=runner._pending_approval_ids(snapshot),
        )
        return runner._result(snapshot)
    if resumed:
        runner._set_run_status(snapshot, "running")
        snapshot.updated_at = utc_now()
    return None


def prepare_execution(runner: GovernedGraph, snapshot: ExecutionRunSnapshot) -> bool:
    control = runner._control()
    if runner._cancel_requested.is_set() or (
        isinstance(control, dict) and control.get("cancel_requested")
    ):
        if snapshot.status not in RUN_TERMINAL_STATUSES:
            runner._set_run_status(snapshot, "cancelled")
            snapshot.updated_at = utc_now()
            runner._persist(snapshot)
            runner._emit("graph_run_cancelled", reason="已请求取消运行。")
        return True
    runner.board.bind_invalidated_artifacts(snapshot.invalidated_artifact_ids)
    runner._set_run_status(snapshot, "running")
    if not runner.control_path.exists():
        runner._write_control(pause_requested=False, cancel_requested=False)
    runner._reserved_tokens = snapshot.usage.tokens
    runner._reserved_cost = snapshot.usage.cost
    runner._tool_semaphore = Semaphore(
        snapshot.graph.governance.max_concurrent_tool_calls
    )
    runner._persist(snapshot)
    return False


def start_plan(
    runner: GovernedGraph, graph: ExecutionGraph, snapshot: ExecutionRunSnapshot
) -> None:
    timeout_seconds = snapshot.graph.governance.timeout_seconds
    runner._active_deadline_at = (
        runner._deadline_at
        if runner._deadline_at is not None
        else monotonic() + timeout_seconds
        if timeout_seconds is not None
        else None
    )
    runner._emit(
        "main_agent_plan_started",
        actor="main_agent.plan_agent",
        graph_id=graph.graph_id,
        revision=graph.revision,
        message=(
            "Main Agent is materializing the initial ExecutionGraph "
            "from the accepted request and installed capabilities."
        ),
    )
    runner._emit(
        "graph_run_started",
        graph_id=graph.graph_id,
        revision=graph.revision,
        actor="main_agent",
        message="Main Agent started the governed ExecutionGraph.",
    )
    runner._emit_main_agent_progress(
        phase="graph_start",
        current_action=f"ExecutionGraph {graph.graph_id} 已在第 {graph.revision} 个修订版本启动",
        next_action="展开延迟 compound 节点并计算可执行前沿",
    )


def advance_frontiers(
    runner: GovernedGraph,
    snapshot: ExecutionRunSnapshot,
    started: float,
    max_steps: int | None,
) -> ExecutionRunResult | None:
    step_count = 0
    while True:
        runner._enforce_run_controls(snapshot, started)
        graph = graph_planning.expand_ready_compounds(runner, snapshot)
        graph = graph_planning.apply_pending_patches(runner, snapshot, graph)
        snapshot.graph = graph
        stopped = _check_frontier(runner, snapshot)
        if stopped is not None:
            return stopped
        frontier = _select_frontier(runner, snapshot, graph)
        if frontier is None:
            return None
        _publish_frontier(runner, graph, frontier)
        frontier_outcomes = graph_nodes.execute_frontier(runner, snapshot, frontier)
        for outcome_index, outcome in enumerate(frontier_outcomes):
            _record_outcome(runner, snapshot, outcome)
            _announce_outcome(runner, snapshot, graph, frontier_outcomes, outcome_index)
        snapshot.updated_at = utc_now()
        graph_planning.refresh_compound_statuses(runner, snapshot)
        graph = graph_planning.evaluate_frontier(runner, snapshot, graph, frontier)
        snapshot.graph = graph
        runner._persist(snapshot)
        if snapshot.status in {"paused", "waiting_approval"}:
            return runner._result(snapshot)
        step_count += 1
        pending_after_step = runner._node_ids(snapshot, "pending") | runner._node_ids(
            snapshot, "waiting"
        )
        if max_steps is not None and step_count >= max_steps and pending_after_step:
            runner._set_run_status(snapshot, "paused")
            snapshot.updated_at = utc_now()
            runner._persist(snapshot)
            runner._emit(
                "graph_step_yielded",
                step_count=step_count,
                pending_node_ids=sorted(pending_after_step),
                graph_revision=snapshot.graph.revision,
            )
            return runner._result(snapshot)


def _check_frontier(
    runner: GovernedGraph, snapshot: ExecutionRunSnapshot
) -> ExecutionRunResult | None:
    if runner._rejected_approval_ids(snapshot):
        runner._mark_approval_rejection(snapshot)
        runner._persist(snapshot)
        return runner._result(snapshot)
    if snapshot.status == "waiting_approval":
        runner._persist(snapshot)
        runner._emit(
            "graph_run_waiting_approval",
            approval_ids=runner._pending_approval_ids(snapshot),
        )
        return runner._result(snapshot)
    if snapshot.status == "paused":
        runner._persist(snapshot)
        return runner._result(snapshot)
    return None


def _select_frontier(
    runner: GovernedGraph, snapshot: ExecutionRunSnapshot, graph: ExecutionGraph
) -> list[ExecutionNode] | None:
    completed = runner._node_ids(snapshot, "completed")
    skipped = runner._node_ids(snapshot, "skipped")
    failed = runner._node_ids(snapshot, "failed")
    pending = runner._node_ids(snapshot, "pending") | runner._node_ids(
        snapshot, "waiting"
    )

    blocked = runner.scheduler.blocked_leaf_nodes(
        graph,
        failed_node_ids=failed,
        active_node_ids=pending,
    )
    for node in blocked:
        state = snapshot.node_states[node.node_id]
        runner._set_node_status(state, "skipped")
        state.error = "blocked_by_failed_dependency"
        state.completed_at = utc_now()
        runner._emit("graph_node_blocked", node_id=node.node_id)
    graph_planning.refresh_compound_statuses(runner, snapshot)

    pending = runner._node_ids(snapshot, "pending") | runner._node_ids(
        snapshot, "waiting"
    )
    if not pending:
        return None

    ready = runner.scheduler.ready_leaf_nodes(
        graph,
        completed_node_ids=completed,
        skipped_node_ids=skipped,
        failed_node_ids=failed,
        active_node_ids=pending,
    )
    if not ready:
        raise GraphExecutionError(
            f"execution graph stalled: {','.join(sorted(pending))}"
        )
    return graph_planning.governed_frontier(runner, graph, ready)


def _publish_frontier(
    runner: GovernedGraph, graph: ExecutionGraph, frontier: list[ExecutionNode]
) -> None:
    runner._emit(
        "graph_frontier_ready",
        node_ids=[node.node_id for node in frontier],
        revision=graph.revision,
    )
    runner._emit_main_agent_progress(
        phase="frontier_ready",
        current_action=(
            "当前可执行前沿：" + ", ".join(node.node_id for node in frontier)
        ),
        next_action=("执行可执行节点：" + ", ".join(node.node_id for node in frontier)),
    )


def _record_outcome(
    runner: GovernedGraph, snapshot: ExecutionRunSnapshot, outcome: NodeOutcome
) -> None:
    snapshot.node_states[outcome.node.node_id] = outcome.state
    if outcome.output is not None:
        snapshot.usage = runner._add_usage(snapshot.usage, outcome.output.usage)
        if outcome.output.control_requests:
            snapshot.pending_control_requests.extend(outcome.output.control_requests)
            for request in outcome.output.control_requests:
                runner._emit(
                    "subagent_control_request",
                    node_id=outcome.node.node_id,
                    request=request.model_dump(mode="json"),
                )
        graph_artifacts.enforce_total_budget(runner, snapshot)
    if (
        outcome.error is not None
        and not isinstance(outcome.error, GraphCancelledError)
        and outcome.node.failure_mode == "halt"
    ):
        runner._set_run_status(snapshot, "failed")
        runner._persist(snapshot)
        raise GraphExecutionError(
            f"execution node failed: {outcome.node.node_id}: {outcome.state.error}"
        ) from outcome.error


def _announce_outcome(
    runner: GovernedGraph,
    snapshot: ExecutionRunSnapshot,
    graph: ExecutionGraph,
    frontier_outcomes: list[NodeOutcome],
    outcome_index: int,
) -> None:
    outcome = frontier_outcomes[outcome_index]
    remaining = len(frontier_outcomes) - outcome_index - 1
    fallback_current = (
        f"Subagent {outcome.node.node_id} 已返回 "
        f"{outcome.state.status}"
        + (
            f"；产物：{', '.join(outcome.state.output_artifact_ids)}"
            if outcome.state.output_artifact_ids
            else ""
        )
    )
    fallback_next = (
        "处理剩余可执行节点的结果" if remaining else "评估 Board 并决定下一步图操作"
    )
    observed = runner._observe_main_agent_progress(
        {
            "event": "subagent_completed",
            "run_id": snapshot.run_id,
            "thread_id": snapshot.thread_id,
            "request_id": snapshot.request_id,
            "graph_revision": graph.revision,
            "objective": graph.objective,
            "domain_id": graph.domain_id,
            "node_id": outcome.node.node_id,
            "capability": outcome.node.capability,
            "status": outcome.state.status,
            "output_artifact_ids": list(outcome.state.output_artifact_ids),
            "messages": list(outcome.output.messages)
            if outcome.output is not None
            else [],
            "remaining_ready_nodes": [
                item.node.node_id for item in frontier_outcomes[outcome_index + 1 :]
            ],
        }
    )
    runner._emit_main_agent_progress(
        phase="subagent_result",
        current_action=observed.get("current", fallback_current)
        if observed
        else fallback_current,
        next_action=observed.get("next", fallback_next) if observed else fallback_next,
        source="llm" if observed else "runtime",
        node_id=outcome.node.node_id,
    )


def evaluate_completion(
    runner: GovernedGraph, snapshot: ExecutionRunSnapshot
) -> list[GateEvaluation]:
    snapshot.gate_evaluations = graph_gates.evaluate_gates(runner, snapshot)
    graph_planning.refresh_compound_statuses(runner, snapshot)
    blocking = [
        gate
        for gate in snapshot.gate_evaluations
        if gate.blocking and gate.verdict != "pass"
    ]
    runner._set_run_status(snapshot, "gated" if blocking else "completed")
    snapshot.updated_at = utc_now()
    runner._persist(snapshot)
    return blocking


def finish_execution(
    runner: GovernedGraph,
    snapshot: ExecutionRunSnapshot,
    blocking: list[GateEvaluation],
) -> ExecutionRunResult:
    if snapshot.status == "completed":
        runner._record_episodic_memory(snapshot)
    runner._emit(
        "graph_run_finished",
        status=snapshot.status,
        blocking_gate_ids=[gate.gate_id for gate in blocking],
    )
    runner._emit_main_agent_progress(
        phase="delivery",
        current_action=f"ExecutionGraph 已以 {snapshot.status} 状态完成",
        next_action="持久化最终 Artifact 并完成交付",
        status=snapshot.status,
    )
    return runner._result(snapshot)


def interrupt(
    runner: GovernedGraph,
    snapshot: ExecutionRunSnapshot,
    status: Literal["timed_out", "cancelled"],
) -> ExecutionRunResult:
    runner._set_run_status(snapshot, status)
    snapshot.updated_at = utc_now()
    for state in snapshot.node_states.values():
        if state.status in {"pending", "waiting", "running"}:
            runner._set_node_status(state, "cancelled")
            state.completed_at = utc_now()
    runner._persist(snapshot)
    runner._emit(f"graph_run_{status}")
    return runner._result(snapshot)
