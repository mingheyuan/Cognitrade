"""Graph identity, runtime dependencies, state transitions and progress events."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from threading import Event, RLock, Semaphore
from time import perf_counter
from typing import TYPE_CHECKING, Any, Protocol, TypedDict, cast

from research_system.runtime.core.approvals import (
    HumanApprovalStore,
)
from research_system.runtime.core.artifact_board import ArtifactBoard
from research_system.runtime.core.tool_registry import CoreToolRegistry
from research_system.runtime.domain_packs.registry import DomainPackRegistry
from research_system.runtime.event_store import (
    append_canonical_event,
    record_runtime_failure,
)
from research_system.runtime.execution.core.execution_graph import (
    ExecutionGraphScheduler,
)
from research_system.runtime.planning.capability_planner import CapabilityDynamicPlanner
from research_system.runtime.storage.jsonl import write_json
from research_system.schemas.artifacts import (
    ArtifactRecord,
)
from research_system.schemas.core_runtime import PlanDecision
from research_system.schemas.events import EventEnvelope
from research_system.schemas.execution_graph import (
    ExecutionGraph,
    ExecutionGraphPatch,
    ExecutionNode,
)
from research_system.schemas.execution_runtime import (
    ExecutionRunSnapshot,
    ExecutionUsage,
    NodeExecutionOutput,
    NodeExecutionState,
)
from research_system.schemas.state_machine import (
    NodeStatus,
    RunStatus,
    transition_status,
)

if TYPE_CHECKING:
    from research_system.services.memory.layers import LayeredMemoryStore


def utc_now() -> datetime:
    return datetime.now(UTC)


class DynamicGraphPlanner(Protocol):
    def expand_compound(
        self,
        *,
        graph: ExecutionGraph,
        compound: ExecutionNode,
        artifacts: list[ArtifactRecord],
    ) -> ExecutionGraphPatch: ...

    def evaluate_frontier(
        self,
        *,
        graph: ExecutionGraph,
        frontier: list[ExecutionNode],
        artifacts: list[ArtifactRecord],
    ) -> ExecutionGraphPatch | None: ...

    def decide_expand_compound(
        self,
        *,
        graph: ExecutionGraph,
        compound: ExecutionNode,
        artifacts: list[ArtifactRecord],
    ) -> PlanDecision: ...

    def decide_frontier(
        self,
        *,
        graph: ExecutionGraph,
        frontier: list[ExecutionNode],
        artifacts: list[ArtifactRecord],
    ) -> PlanDecision: ...


@dataclass(frozen=True)
class NodeOutcome:
    node: ExecutionNode
    state: NodeExecutionState
    output: NodeExecutionOutput | None = None
    error: Exception | None = None


class _Injection(TypedDict):
    kind: str
    target: str
    count: int
    reason: str


class GraphPaused(Exception):
    pass


class GraphEvents:
    """Shared execution state and the ordered event stream for a single graph."""

    def __init__(
        self,
        *,
        registry: DomainPackRegistry,
        run_root: Path,
        event_callback: Callable[[dict[str, Any]], None] | None = None,
        dynamic_planner: DynamicGraphPlanner | None = None,
        memory_store: LayeredMemoryStore | None = None,
        tool_registry: CoreToolRegistry | None = None,
        skill_runtime_factory: Callable[[str, str | None], Any] | None = None,
        settings: Any | None = None,
        llm_provider: Any | None = None,
        cache_root: Path | None = None,
        failure_injections: list[dict[str, Any]] | None = None,
        progress_observer: Callable[[dict[str, Any]], dict[str, str] | None]
        | None = None,
        turn_id: str | None = None,
        user_id: str | None = None,
        tenant_id: str | None = None,
        task_type: str = "regular",
        execution_mode: str = "graph",
        deadline_at: float | None = None,
    ) -> None:
        self.registry = registry
        self.run_root = Path(run_root)
        self.run_root.mkdir(parents=True, exist_ok=True)
        self.board = ArtifactBoard(self.run_root / "artifact_board.jsonl")
        self.approvals = HumanApprovalStore(self.run_root / "approvals.jsonl")
        self.snapshot_path = self.run_root / "execution_snapshot.json"
        self.graph_path = self.run_root / "execution_graph.json"
        self.events_path = self.run_root / "execution_events.jsonl"
        self.control_path = self.run_root / "execution_control.json"
        self.event_callback = event_callback
        self.dynamic_planner: DynamicGraphPlanner | CapabilityDynamicPlanner | None = (
            dynamic_planner
        )
        self.memory_store = memory_store
        self.tool_registry = tool_registry
        self.skill_runtime_factory = skill_runtime_factory
        self.settings = settings
        self.llm_provider = llm_provider
        self.progress_observer = progress_observer
        self.cache_root = (
            Path(cache_root) if cache_root is not None else self.run_root / "cache"
        )
        self.scheduler = ExecutionGraphScheduler()
        self._cancel_requested = Event()
        self._node_cancellations: dict[str, Event] = {}
        self._patches: list[ExecutionGraphPatch] = []
        self._lock = RLock()
        self._reserved_tokens = 0
        self._reserved_cost = 0.0
        self._run_id: str | None = self.run_root.name
        self._thread_id: str | None = None
        self._request_id: str | None = None
        self._user_id = user_id
        self._tenant_id = tenant_id
        self._turn_id = turn_id
        self._task_type = task_type
        self._execution_mode = execution_mode
        self._deadline_at = deadline_at
        self._active_deadline_at = deadline_at
        self._graph_revision: int | None = None
        self._tool_semaphore: Semaphore | None = None
        self._progress_policy: dict[str, Any] = {}
        self._progress_model_updates = 0
        self._progress_last_model_at = 0.0
        self._failure_injections: list[_Injection] = [
            {
                "kind": str(row.get("kind") or "").strip(),
                "target": str(row.get("target") or "").strip(),
                "count": max(int(row.get("count") or 1), 0),
                "reason": str(row.get("reason") or "评估失败注入").strip(),
            }
            for row in failure_injections or ()
            if isinstance(row, dict)
        ]

    def _bind_execution(
        self,
        graph: ExecutionGraph,
        run_id: str,
        thread_id: str,
        request_id: str,
        user_id: str | None,
        tenant_id: str | None,
    ) -> None:
        self._run_id = run_id
        self._thread_id = thread_id
        self._request_id = request_id
        self._user_id = user_id
        self._tenant_id = tenant_id
        self._graph_revision = graph.revision
        policy = graph.metadata.get("progress_policy")
        self._progress_policy = dict(policy) if policy else {}
        self._progress_model_updates = 0
        self._progress_last_model_at = 0.0
        self.board.bind_thread(thread_id)

    @staticmethod
    def _set_run_status(snapshot: ExecutionRunSnapshot, status: str) -> None:
        snapshot.status = cast(
            RunStatus,
            transition_status(
                scope="run",
                current=snapshot.status,
                target=status,
            ),
        )

    @staticmethod
    def _set_node_status(state: NodeExecutionState, status: str) -> None:
        state.status = cast(
            NodeStatus,
            transition_status(
                scope="node",
                current=state.status,
                target=status,
            ),
        )

    @staticmethod
    def _graph_domain_version(snapshot: ExecutionRunSnapshot) -> str | None:
        value = str(snapshot.graph.metadata.get("domain_version") or "").strip()
        return value or None

    @classmethod
    def _node_domain_version(
        cls,
        snapshot: ExecutionRunSnapshot,
        node: ExecutionNode,
    ) -> str | None:
        value = str(node.metadata.get("domain_version") or "").strip()
        return value or cls._graph_domain_version(snapshot)

    def _consume_failure_injection(self, kind: str, target: str) -> str | None:
        with self._lock:
            for injection in self._failure_injections:
                if (
                    injection["kind"] == kind
                    and injection["target"] == target
                    and injection["count"] > 0
                ):
                    injection["count"] -= 1
                    reason = injection["reason"]
                    self._emit(
                        "evaluation_failure_injected",
                        injection_kind=kind,
                        injection_target=target,
                        reason=reason,
                        remaining_count=injection["count"],
                    )
                    return reason
        return None

    def _emit(self, event_type: str, **payload: Any) -> None:
        revision = payload.get("revision", self._graph_revision)
        if isinstance(revision, int):
            self._graph_revision = revision
        event = {
            "run_id": self._run_id or "unknown",
            "thread_id": self._thread_id or "unknown",
            "request_id": self._request_id or "unknown",
            "user_id": self._user_id,
            "tenant_id": self._tenant_id,
            "turn_id": self._turn_id,
            "task_type": self._task_type,
            "execution_mode": self._execution_mode,
            "graph_revision": revision,
            "event_type": event_type,
            "actor": payload.get("actor", "execution_graph_runner"),
            **payload,
        }
        event = EventEnvelope.model_validate(event).model_dump(mode="json")
        with self._lock:
            event["sequence"] = 0
            event = append_canonical_event(self.events_path, event)
        if self.event_callback is not None:
            self.event_callback(event)

    def _emit_main_agent_progress(
        self,
        *,
        phase: str,
        current_action: str,
        next_action: str,
        status: str = "running",
        source: str = "runtime",
        node_id: str | None = None,
        progress_percent: float | None = None,
        stage_index: int | None = None,
        stage_total: int | None = None,
        progress_details: dict[str, Any] | None = None,
    ) -> None:
        """Publish a factual or Main Agent-generated graph update."""
        current = str(current_action).strip()
        next_step = str(next_action).strip()
        details = {
            "progress_percent": progress_percent,
            "stage_index": stage_index,
            "stage_total": stage_total,
            **dict(progress_details or {}),
        }
        self._emit(
            "agent_progress",
            actor="main_agent",
            progress_kind="main_agent_graph",
            phase=phase,
            status=status,
            progress_source=source,
            node_id=node_id,
            current_action=current,
            next_action=next_step,
            message=f"当前：{current}；下一步：{next_step}",
            **{key: value for key, value in details.items() if value is not None},
        )
        # A small latest-value projection lets batch polling avoid re-reading
        # the execution graph or an ever-growing event log on every refresh.
        with self._lock:
            write_json(
                self.run_root / "execution_progress.json",
                {
                    "node_id": node_id,
                    "phase": phase,
                    "status": status,
                    "current_action": current,
                    "next_action": next_step,
                    **{
                        key: value
                        for key, value in details.items()
                        if key
                        in {
                            "progress_percent",
                            "stage_index",
                            "stage_total",
                            "uzi_stage",
                            "completed_stages",
                            "stage_phase",
                            "progress_scope",
                            "workflow_phase",
                            "workflow_completed_stages",
                            "workflow_total_stages",
                            "analysis_cycle",
                            "request_phase",
                            "request_attempt",
                            "request_timing",
                            "cache_hit",
                            "cache_reason",
                        }
                        and value is not None
                    },
                },
            )

    def _emit_observer_progress(self, payload: dict[str, Any]) -> None:
        self._emit_main_agent_progress(
            phase=str(payload.get("phase") or "tool_result"),
            status=str(payload.get("status") or "running"),
            source=str(payload.get("progress_source") or "llm"),
            node_id=str(payload.get("node_id") or "") or None,
            current_action=str(payload.get("current_action") or ""),
            next_action=str(payload.get("next_action") or ""),
            progress_percent=payload.get("progress_percent"),
            stage_index=payload.get("stage_index"),
            stage_total=payload.get("stage_total"),
            progress_details={
                key: value
                for key, value in payload.items()
                if key
                not in {
                    "node_id",
                    "phase",
                    "status",
                    "progress_source",
                    "current_action",
                    "next_action",
                    "progress_percent",
                    "stage_index",
                    "stage_total",
                }
            },
        )

    def _observe_main_agent_progress(
        self, facts: dict[str, Any]
    ) -> dict[str, str] | None:
        if self.progress_observer is None:
            return None
        policy = self._progress_policy
        try:
            max_updates = max(int(policy.get("max_model_updates") or 0), 0)
        except (TypeError, ValueError) as exc:
            # A legacy nonnumeric observer budget meant unlimited updates.
            record_runtime_failure("graph.observer_max_updates", exc)
            max_updates = 0
        if max_updates and self._progress_model_updates >= max_updates:
            if self._progress_model_updates == max_updates:
                self._emit(
                    "main_agent_progress_budget_exhausted",
                    progress_model_updates=self._progress_model_updates,
                    max_model_updates=max_updates,
                )
            return None
        try:
            min_interval = max(float(policy.get("min_interval_seconds") or 0.0), 0.0)
        except (TypeError, ValueError) as exc:
            # Old policies without a numeric interval allowed consecutive updates.
            record_runtime_failure("graph.observer_interval", exc)
            min_interval = 0.0
        now = perf_counter()
        if (
            min_interval
            and self._progress_last_model_at
            and now - self._progress_last_model_at < min_interval
        ):
            return None
        self._progress_model_updates += 1
        self._progress_last_model_at = now
        try:
            return self.progress_observer(facts)
        except Exception as exc:  # noqa: BLE001 - A failed optional observer cannot change execution results.
            record_runtime_failure("graph.progress_observer", exc)
            return None

    @staticmethod
    def _node_ids(snapshot: ExecutionRunSnapshot, status: str) -> set[str]:
        return {
            node_id
            for node_id, state in snapshot.node_states.items()
            if state.status == status
        }

    @staticmethod
    def _node(graph: ExecutionGraph, node_id: str) -> ExecutionNode:
        for node in graph.nodes:
            if node.node_id == node_id:
                return node
        raise KeyError(f"unknown execution graph node: {node_id}")

    @staticmethod
    def _add_usage(left: ExecutionUsage, right: ExecutionUsage) -> ExecutionUsage:
        return ExecutionUsage(
            tokens=left.tokens + right.tokens,
            cost=left.cost + right.cost,
            duration_seconds=left.duration_seconds + right.duration_seconds,
        )
