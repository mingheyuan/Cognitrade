"""Public graph API and lifecycle transitions for a single run."""

from __future__ import annotations

from time import perf_counter
from typing import cast

from research_system.runtime.event_store import (
    record_runtime_failure,
)
from research_system.runtime.execution.core import (
    graph_artifacts,
    graph_planning,
    graph_schedule,
)
from research_system.runtime.execution.core.execution_context import (
    ExecutionNodeContext,
    GraphCancelledError,
    GraphExecutionError,
    GraphGovernanceError,
    GraphTimedOutError,
)
from research_system.runtime.execution.core.execution_graph import (
    apply_execution_graph_patch,
)
from research_system.runtime.execution.core.graph_approvals import GovernedGraph
from research_system.runtime.execution.core.graph_events import (
    DynamicGraphPlanner,
    GraphPaused,
    utc_now,
)
from research_system.schemas.artifacts import (
    ArtifactDraft,
)
from research_system.schemas.execution_graph import (
    ExecutionGraph,
    ExecutionGraphPatch,
)
from research_system.schemas.execution_runtime import (
    ExecutionRunResult,
    ExecutionRunSnapshot,
    GraphStepOutcome,
    NodeExecutionState,
)
from research_system.schemas.state_machine import (
    RUN_TERMINAL_STATUSES,
    NodeStatus,
    transition_status,
)


class ExecutionGraphRunner(GovernedGraph):
    """Domain-neutral, artifact-only executor for the canonical graph protocol."""

    def submit_patch(self, patch: ExecutionGraphPatch) -> None:
        if patch.actor != "main_agent.plan_agent":
            raise GraphGovernanceError(
                "only the Main Agent PlanAgent role may submit a graph patch"
            )
        snapshot = self._load_snapshot()
        with self._lock:
            if snapshot is not None and patch.patch_id in snapshot.applied_patch_ids:
                self._emit(
                    "graph_patch_duplicate_ignored",
                    patch_id=patch.patch_id,
                    revision=snapshot.graph.revision,
                )
                return
            if snapshot is not None and patch.base_revision != snapshot.graph.revision:
                self._emit(
                    "graph_patch_rejected",
                    patch_id=patch.patch_id,
                    base_revision=patch.base_revision,
                    current_revision=snapshot.graph.revision,
                    reason="ExecutionGraph 版本已过期。",
                )
                raise GraphExecutionError(
                    f"stale graph patch: {patch.base_revision}!={snapshot.graph.revision}"
                )
            if snapshot is not None:
                try:
                    apply_execution_graph_patch(snapshot.graph, patch)
                except ValueError as exc:
                    self._emit(
                        "graph_patch_rejected",
                        patch_id=patch.patch_id,
                        base_revision=patch.base_revision,
                        reason=f"{exc.__class__.__name__}: {exc}",
                    )
                    raise GraphExecutionError(
                        f"graph patch preflight failed: {exc}"
                    ) from exc
            missing_cancellations = [
                node_id
                for node_id in patch.cancel_in_flight_node_ids
                if node_id not in self._node_cancellations
            ]
            if missing_cancellations:
                self._emit(
                    "graph_patch_rejected",
                    patch_id=patch.patch_id,
                    base_revision=patch.base_revision,
                    reason="取消目标当前未在运行。",
                    node_ids=missing_cancellations,
                )
                raise GraphGovernanceError(
                    "in-flight cancellation target is not running: "
                    + ",".join(missing_cancellations)
                )
            self._patches.append(patch)
            for node_id in patch.cancel_in_flight_node_ids:
                cancellation = self._node_cancellations.get(node_id)
                if cancellation is not None:
                    cancellation.set()
        self._emit(
            "graph_patch_requested",
            patch_id=patch.patch_id,
            base_revision=patch.base_revision,
            actor=patch.actor,
            cancel_in_flight_node_ids=patch.cancel_in_flight_node_ids,
            patch=patch.model_dump(mode="json"),
        )

    def run(
        self,
        *,
        graph: ExecutionGraph,
        run_id: str,
        thread_id: str,
        request_id: str,
        user_id: str | None = None,
        tenant_id: str | None = None,
        seed_artifacts: list[ArtifactDraft] | None = None,
        resume: bool = False,
        max_steps: int | None = None,
    ) -> ExecutionRunResult:
        self._bind_execution(graph, run_id, thread_id, request_id, user_id, tenant_id)
        snapshot = self._load_snapshot() if resume else None
        if snapshot is None:
            snapshot = self._new_snapshot(
                graph=graph,
                run_id=run_id,
                thread_id=thread_id,
                request_id=request_id,
                user_id=user_id,
                tenant_id=tenant_id,
            )
            graph_artifacts.seed_artifacts(
                self, snapshot, seed_artifacts if seed_artifacts is not None else []
            )
            waiting = graph_schedule.check_admission(self, snapshot, False)
        else:
            self._user_id = snapshot.user_id
            self._tenant_id = snapshot.tenant_id
            self._validate_resume_identity(
                snapshot=snapshot,
                graph=graph,
                run_id=run_id,
                thread_id=thread_id,
                request_id=request_id,
            )
            graph = snapshot.graph
            if snapshot.status in {
                "completed",
                "completed_partial",
                "gated",
                "failed",
                "cancelled",
                "timed_out",
            }:
                return self._result(snapshot)
            waiting = graph_schedule.check_admission(self, snapshot, True)
        if waiting is not None:
            return waiting
        if graph_schedule.prepare_execution(self, snapshot):
            return self._result(snapshot)
        started = perf_counter()
        graph_schedule.start_plan(self, graph, snapshot)
        terminal_snapshot_persisted = False
        try:
            stopped = graph_schedule.advance_frontiers(
                self, snapshot, started, max_steps
            )
            if stopped is not None:
                return stopped
            blocking = graph_schedule.evaluate_completion(self, snapshot)
            terminal_snapshot_persisted = True
            return graph_schedule.finish_execution(self, snapshot, blocking)
        except GraphTimedOutError:
            return graph_schedule.interrupt(self, snapshot, "timed_out")
        except GraphCancelledError:
            return graph_schedule.interrupt(self, snapshot, "cancelled")
        except GraphPaused:
            return self._result(snapshot)
        except Exception as exc:  # noqa: BLE001 - The run owns durable terminal state and persists failure before propagation.
            record_runtime_failure("graph.run", exc)
            return self._resolve_run_failure(snapshot, exc, terminal_snapshot_persisted)

    def _resolve_run_failure(
        self,
        snapshot: ExecutionRunSnapshot,
        error: Exception,
        terminal_snapshot_persisted: bool,
    ) -> ExecutionRunResult:
        if terminal_snapshot_persisted and snapshot.status in RUN_TERMINAL_STATUSES:
            # The graph result and its artifacts are already durable. A
            # best-effort observer (for example episodic memory or final
            # event publication) must not retroactively turn a completed
            # research run into a failure.
            try:
                self._emit(
                    "graph_post_completion_error",
                    status=snapshot.status,
                    error=f"{type(error).__name__}: {str(error)[:500]}",
                )
            except Exception as delivery_error:  # noqa: BLE001 - An unavailable event sink cannot invalidate a committed graph.
                record_runtime_failure("graph.terminal_event", delivery_error)
            return self._result(snapshot)
        if snapshot.status not in RUN_TERMINAL_STATUSES | {"paused"}:
            self._set_run_status(snapshot, "failed")
            snapshot.updated_at = utc_now()
            self._persist(snapshot)
        raise error

    def step(
        self,
        *,
        graph: ExecutionGraph,
        run_id: str,
        thread_id: str,
        request_id: str,
        user_id: str | None = None,
        tenant_id: str | None = None,
        seed_artifacts: list[ArtifactDraft] | None = None,
        resume: bool = False,
    ) -> GraphStepOutcome:
        """Advance exactly one frontier and return at a RegularExecutor safe point."""
        result = self.run(
            graph=graph,
            run_id=run_id,
            thread_id=thread_id,
            request_id=request_id,
            user_id=user_id,
            tenant_id=tenant_id,
            seed_artifacts=seed_artifacts,
            resume=resume,
            max_steps=1,
        )
        status = result.snapshot.status
        control = self._control()
        externally_paused = bool(
            control.get("pause_requested") or control.get("cancel_requested")
        )
        should_continue = status == "paused" and not externally_paused
        return GraphStepOutcome(
            result=result,
            progressed=True,
            safe_point=True,
            should_continue=should_continue,
        )

    def recover_terminal(self) -> ExecutionRunResult:
        """Reopen a timed-out terminal graph through an explicit continuation.

        The original terminal snapshot is preserved by the enclosing Turn
        history.  This method only prepares the Graph checkpoint for the new
        continuation; normal progress still goes through ``step``.
        """
        snapshot = self._load_snapshot()
        if snapshot is None:
            raise GraphExecutionError(
                "cannot recover a run without an execution snapshot"
            )
        if snapshot.status not in {"timed_out", "failed", "cancelled"}:
            raise GraphExecutionError(
                f"graph recovery requires a terminal recoverable status, got {snapshot.status}"
            )
        source_status = snapshot.status
        for node_id, state in snapshot.node_states.items():
            if state.status not in {"failed", "cancelled", "timed_out"}:
                continue
            self._set_node_status(state, "pending")
            state.error = "reopened_by_recovery_continuation"
            state.started_at = None
            state.completed_at = None
            node = self._node(snapshot.graph, node_id)
            if node.status != "pending":
                node.status = cast(
                    NodeStatus,
                    transition_status(
                        scope="node", current=node.status, target="pending"
                    ),
                )
        self._set_run_status(snapshot, "paused")
        snapshot.updated_at = utc_now()
        self._write_control(pause_requested=False, cancel_requested=False)
        self._persist(snapshot)
        self._emit(
            "graph_recovery_continuation_prepared",
            source_status=source_status,
            pending_node_ids=sorted(
                node_id
                for node_id, state in snapshot.node_states.items()
                if state.status == "pending"
            ),
        )
        return self._result(snapshot)

    def recover_worker_restart(self) -> ExecutionRunResult:
        """Requeue in-flight nodes after a process dies at a checkpoint."""
        snapshot = self._load_snapshot()
        if snapshot is None:
            raise GraphExecutionError(
                "cannot recover a run without an execution snapshot"
            )
        if snapshot.status != "running":
            return self._result(snapshot)
        requeued: list[str] = []
        for node_id, state in snapshot.node_states.items():
            if state.status != "running":
                continue
            self._set_node_status(state, "pending")
            state.error = "requeued_after_worker_restart"
            state.started_at = None
            state.completed_at = None
            node = self._node(snapshot.graph, node_id)
            if node.status != "pending":
                node.status = cast(
                    NodeStatus,
                    transition_status(
                        scope="node", current=node.status, target="pending"
                    ),
                )
            requeued.append(node_id)
        self._set_run_status(snapshot, "paused")
        snapshot.updated_at = utc_now()
        control = self._control()
        self._write_control(
            pause_requested=False,
            cancel_requested=bool(control.get("cancel_requested")),
        )
        self._persist(snapshot)
        self._emit(
            "graph_running_nodes_requeued_after_restart",
            node_ids=sorted(requeued),
        )
        return self._result(snapshot)

    def resume(self) -> ExecutionRunResult:
        snapshot = self._load_snapshot()
        if snapshot is None:
            raise GraphExecutionError(
                "cannot resume a run without an execution snapshot"
            )
        # A process crash can leave a node marked running without a live worker.
        # Requeue those nodes before entering the normal scheduler loop.
        recovered = False
        for node_id, state in snapshot.node_states.items():
            if state.status != "running":
                continue
            self._set_node_status(state, "pending")
            state.error = "requeued_after_worker_restart"
            state.started_at = None
            state.completed_at = None
            node = self._node(snapshot.graph, node_id)
            node.status = cast(
                NodeStatus,
                transition_status(scope="node", current=node.status, target="pending"),
            )
            recovered = True
        if recovered:
            self._set_run_status(snapshot, "paused")
            snapshot.updated_at = utc_now()
            self._persist(snapshot)
            self._emit("graph_running_nodes_requeued_after_restart")
        if snapshot.status in {"gated", "completed_partial"}:
            # An explicit resume may re-evaluate gates or newly available
            # inputs. Completed runs remain non-resumable; these two statuses
            # are the recoverable terminal outcomes of a partial Graph run.
            self._set_run_status(snapshot, "paused")
            snapshot.updated_at = utc_now()
            self._persist(snapshot)
        control = self._control()
        self._write_control(
            pause_requested=False,
            cancel_requested=bool(control.get("cancel_requested")),
        )
        return self.run(
            graph=snapshot.graph,
            run_id=snapshot.run_id,
            thread_id=snapshot.thread_id,
            request_id=snapshot.request_id,
            user_id=snapshot.user_id,
            tenant_id=snapshot.tenant_id,
            resume=True,
        )

    def rerun_from(self, node_id: str) -> ExecutionRunSnapshot:
        snapshot = self._load_snapshot()
        if snapshot is None:
            raise GraphExecutionError("cannot rerun without an execution snapshot")
        rerun_ids = {
            node_id,
            *self.scheduler.dependency_descendants(snapshot.graph, node_id),
        }
        invalidated_artifact_ids = graph_planning.affected_artifacts(
            self, snapshot, snapshot.graph, rerun_ids
        )
        snapshot.invalidated_artifact_ids = list(
            dict.fromkeys(
                [*snapshot.invalidated_artifact_ids, *sorted(invalidated_artifact_ids)]
            )
        )
        self.board.bind_invalidated_artifacts(snapshot.invalidated_artifact_ids)
        for rerun_id in rerun_ids:
            node = self._node(snapshot.graph, rerun_id)
            snapshot.node_states[rerun_id] = NodeExecutionState(node_id=rerun_id)
            node.status = cast(
                NodeStatus,
                transition_status(scope="node", current=node.status, target="pending"),
            )
            node.output_artifact_ids = []
            node.attempt_count = 0
        self._set_run_status(snapshot, "paused")
        snapshot.updated_at = utc_now()
        self._persist(snapshot)
        self._emit(
            "graph_partial_rerun_prepared",
            node_id=node_id,
            rerun_node_ids=sorted(rerun_ids),
            invalidated_artifact_ids=sorted(invalidated_artifact_ids),
        )
        return snapshot


__all__ = [
    "DynamicGraphPlanner",
    "ExecutionGraphRunner",
    "ExecutionNodeContext",
    "GraphCancelledError",
    "GraphExecutionError",
    "GraphGovernanceError",
    "GraphTimedOutError",
]
