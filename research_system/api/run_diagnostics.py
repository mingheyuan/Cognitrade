"""Execution events, step progress and usage for scoped Agent OS runs."""

from __future__ import annotations

from collections import Counter
from collections.abc import Mapping
from typing import Any, NamedTuple

from research_system.api.run_access import RunAccess
from research_system.schemas import ExecutionRunSnapshot, MainAgentState

_NODE_EVENTS = {
    "graph_node_started": "running",
    "graph_node_completed": "completed",
    "graph_node_failed": "failed",
    "graph_node_blocked": "blocked",
}


class _CoreView(NamedTuple):
    state: MainAgentState
    turn: Mapping[str, Any]
    status: str


def _parse_core(detail: Mapping[str, Any]) -> _CoreView:
    state = MainAgentState.model_validate(detail["snapshot"])
    turn = detail.get("turn") or {}
    return _CoreView(state, turn, str(turn.get("status") or state.status))


def _parse_selection(turn: Mapping[str, Any]) -> Mapping[str, object]:
    return turn.get("task_selection") or {}


def _latest_node_events(
    events: list[dict[str, object]],
) -> tuple[dict[str, str], dict[str, dict[str, object]]]:
    statuses: dict[str, str] = {}
    progress: dict[str, dict[str, object]] = {}
    for event in events:
        node_id = str(event.get("node_id") or "").strip()
        if not node_id:
            continue
        event_type = str(event.get("event_type") or "")
        if event_type in _NODE_EVENTS:
            statuses[node_id] = _NODE_EVENTS[event_type]
        elif event_type == "agent_progress":
            progress[node_id] = event
    return statuses, progress


def _parse_progress(event: Mapping[str, object]) -> dict[str, object]:
    return {
        "current_action": event.get("current_action"),
        "next_action": event.get("next_action"),
        "progress_phase": event.get("phase"),
        "progress_percent": event.get("progress_percent"),
        "stage_index": event.get("stage_index"),
        "stage_total": event.get("stage_total"),
        "completed_stages": event.get("completed_stages"),
        "stage_phase": event.get("stage_phase"),
    }


def _core_steps(run_id: str, view: _CoreView) -> dict[str, object]:
    state, turn, status = view
    row = {
        "step_index": 1,
        "node_id": "main_agent",
        "node_kind": "agent",
        "capability": "core.conversation.answer",
        "executor": "main_agent",
        "status": status,
        "depends_on": [],
        "tags": ["core", "main_agent"],
        "input_artifact_types": ["request"],
        "output_artifact_types": ["assistant_message"],
        "turn_id": turn.get("turn_id"),
        "task_type": turn.get("task_type") or "regular",
        "execution_mode": turn.get("execution_mode") or state.mode,
    }
    return {
        "run_id": run_id,
        "mode": "core",
        "graph_id": None,
        "domain_id": None,
        "intent": state.intent or "core.conversation.answer",
        "strategy": "core_agent_loop",
        "revision": None,
        "notes": [],
        "status": status,
        "steps": [row],
        "step_counts": {
            "total": 1,
            "active": 1 if status == "running" else 0,
            "completed": 1 if status == "completed" else 0,
            "pending": 0,
        },
        "status_counts": {status: 1},
        "turn": turn,
        "task_selection": _parse_selection(turn),
    }


def _graph_rows(
    snapshot: ExecutionRunSnapshot,
    turn: Mapping[str, Any],
    events: list[dict[str, object]],
) -> list[dict[str, object]]:
    live_node_status, live_node_progress = _latest_node_events(events)
    return [
        {
            "step_index": index,
            "node_id": node.node_id,
            "node_kind": node.node_kind,
            "capability": node.capability,
            "executor": node.executor,
            "objective": node.objective,
            "status": (
                live_node_status.get(node.node_id)
                or (
                    snapshot.node_states[node.node_id].status
                    if node.node_id in snapshot.node_states
                    else node.status
                )
            ),
            "depends_on": list(node.depends_on),
            "tags": list(node.tags),
            "input_artifact_types": [port.artifact_type for port in node.consumes],
            "output_artifact_types": [port.artifact_type for port in node.produces],
            "turn_id": turn.get("turn_id"),
            "task_type": turn.get("task_type") or "regular",
            "execution_mode": turn.get("execution_mode") or "graph",
            **(
                _parse_progress(live_node_progress[node.node_id])
                if node.node_id in live_node_progress
                else {}
            ),
        }
        for index, node in enumerate(snapshot.graph.nodes, start=1)
    ]


class RunDiagnostics(RunAccess):
    def events(
        self,
        run_id: str,
        *,
        user_id: str | None = None,
        tenant_id: str | None = None,
    ) -> dict[str, object]:
        self._assert_run_scope(run_id, user_id=user_id, tenant_id=tenant_id)
        holding_reports = self._fund_holding_reports
        if holding_reports is not None and holding_reports.is_batch(run_id):
            batch = holding_reports.detail(run_id, user_id=user_id, tenant_id=tenant_id)
            events = self._execution_events(run_id)
            return {
                "run_id": run_id,
                "mode": "fund_holding_batch",
                "status": batch["status"],
                "turn": None,
                "task_selection": {},
                "events": events,
                "event_counts": {
                    "events": len(events),
                    "distinct_event_types": len(
                        {str(event.get("event_type") or "") for event in events}
                    ),
                },
            }
        detail = self.agent_os.inspect_run(run_id, include_artifacts=False)
        events = self._execution_events(run_id)
        turn = detail.get("turn") or {}
        status = (
            detail.get("snapshot", {}).get("status")
            if detail.get("mode") == "pending"
            else str(turn.get("status") or "")
            if turn
            else MainAgentState.model_validate(detail["snapshot"]).status
            if detail.get("mode") == "core"
            else self._snapshot(run_id).status
        )
        return {
            "run_id": run_id,
            "mode": detail.get("mode", "graph"),
            "status": status,
            "turn": turn,
            "task_selection": _parse_selection(turn),
            "events": events,
            "event_counts": {
                "events": len(events),
                "distinct_event_types": len(
                    {str(event.get("event_type") or "") for event in events}
                ),
            },
        }

    def trace(
        self,
        run_id: str,
        *,
        user_id: str | None = None,
        tenant_id: str | None = None,
    ) -> dict[str, object]:
        self._assert_run_scope(run_id, user_id=user_id, tenant_id=tenant_id)
        holding_reports = self._fund_holding_reports
        if holding_reports is not None and holding_reports.is_batch(run_id):
            return holding_reports.trace(run_id, user_id=user_id, tenant_id=tenant_id)
        self._require_fund_child_lineage(
            run_id,
            user_id=user_id,
            tenant_id=tenant_id,
        )
        detail = self.agent_os.inspect_run(run_id)
        if detail.get("mode") == "pending":
            return {
                "run_id": run_id,
                "mode": "pending",
                "request": detail.get("request"),
                "snapshot": detail.get("snapshot"),
                "turn": detail.get("turn"),
                "artifacts": [],
                "dynamic_trace": self._execution_events(run_id),
                "event_counts": {
                    "events": len(self._execution_events(run_id)),
                    "graph_events": 0,
                },
            }
        if detail.get("mode") == "core":
            events = self._execution_events(run_id)
            return {
                "run_id": run_id,
                "mode": "core",
                "request": detail.get("request"),
                "snapshot": detail.get("snapshot"),
                "turn": detail.get("turn"),
                "artifacts": detail.get("artifacts") or [],
                "dynamic_trace": events,
                "event_counts": {"events": len(events), "graph_events": 0},
            }
        snapshot = self._snapshot(run_id)
        events = self._execution_events(run_id)
        return {
            "run_id": run_id,
            "request": detail.get("request"),
            "snapshot": snapshot.model_dump(mode="json"),
            "turn": detail.get("turn"),
            "artifacts": detail.get("artifacts") or [],
            "dynamic_trace": events,
            "event_counts": {
                "events": len(events),
                "graph_events": len(events),
            },
        }

    def steps(
        self,
        run_id: str,
        *,
        user_id: str | None = None,
        tenant_id: str | None = None,
    ) -> dict[str, object]:
        self._assert_run_scope(run_id, user_id=user_id, tenant_id=tenant_id)
        holding_reports = self._fund_holding_reports
        if holding_reports is not None and holding_reports.is_batch(run_id):
            return holding_reports.steps(run_id, user_id=user_id, tenant_id=tenant_id)
        detail = self.agent_os.inspect_run(run_id, include_artifacts=False)
        if detail.get("mode") == "pending":
            pending = detail.get("snapshot") or {}
            return {
                "run_id": run_id,
                "mode": "pending",
                "graph_id": None,
                "domain_id": None,
                "intent": pending.get("intent"),
                "strategy": "background_pending",
                "revision": None,
                "notes": [],
                "status": pending.get("status", "received"),
                "steps": [],
                "step_counts": {"total": 0, "active": 0, "completed": 0, "pending": 0},
                "status_counts": {},
            }
        if detail.get("mode") == "core":
            return _core_steps(run_id, _parse_core(detail))
        snapshot = self._snapshot(run_id)
        events = self._execution_events(run_id)
        turn = detail.get("turn") or {}
        rows = _graph_rows(snapshot, turn, events)
        status_counts = Counter(row["status"] for row in rows)
        return {
            "run_id": run_id,
            "turn": detail.get("turn"),
            "graph_id": snapshot.graph.graph_id,
            "domain_id": snapshot.graph.domain_id,
            "intent": self._intent(snapshot),
            "strategy": snapshot.graph.strategy,
            "revision": snapshot.graph.revision,
            "notes": list(snapshot.graph.notes),
            "status": snapshot.status,
            "steps": rows,
            "step_counts": {
                "total": len(rows),
                "active": status_counts.get("running", 0),
                "completed": status_counts.get("completed", 0),
                "pending": status_counts.get("pending", 0),
            },
            "status_counts": dict(status_counts),
            "task_selection": _parse_selection(turn),
        }

    def metrics(
        self,
        run_id: str,
        *,
        user_id: str | None = None,
        tenant_id: str | None = None,
    ) -> dict[str, object]:
        self._assert_run_scope(run_id, user_id=user_id, tenant_id=tenant_id)
        holding_reports = self._fund_holding_reports
        if holding_reports is not None and holding_reports.is_batch(run_id):
            return holding_reports.metrics(run_id, user_id=user_id, tenant_id=tenant_id)
        detail = self.agent_os.inspect_run(run_id, include_artifacts=False)
        event_counts = Counter(
            str(event.get("event_type") or "")
            for event in self._execution_events(run_id)
        )
        if detail.get("mode") == "pending":
            return {
                "run_id": run_id,
                "mode": "pending",
                "status": (detail.get("snapshot") or {}).get("status", "received"),
                "counts": {
                    "nodes": 0,
                    "subagents": 0,
                    "completed_nodes": 0,
                    "failed_nodes": 0,
                    "artifacts": 0,
                    "gates": 0,
                    "tool_calls": 0,
                },
                "tool_call_count": 0,
                "usage": {"tokens": 0, "cost": 0.0, "duration_seconds": 0.0},
                "node_status_counts": {},
                "event_type_counts": dict(event_counts),
                "graph_event_counts": {},
            }
        if detail.get("mode") == "core":
            return self._core_metrics(run_id, _parse_core(detail), event_counts)
        snapshot = self._snapshot(run_id)
        node_status_counts = Counter(
            state.status for state in snapshot.node_states.values()
        )
        return {
            "run_id": run_id,
            "status": snapshot.status,
            "counts": {
                "nodes": len(snapshot.node_states),
                "subagents": sum(
                    1 for node in snapshot.graph.nodes if node.node_kind == "subagent"
                ),
                "completed_nodes": node_status_counts.get("completed", 0),
                "failed_nodes": node_status_counts.get("failed", 0),
                "artifacts": self.agent_os.count_artifacts(run_id),
                "gates": len(snapshot.gate_evaluations),
                "tool_calls": snapshot.tool_call_count,
            },
            "tool_call_count": snapshot.tool_call_count,
            "usage": snapshot.usage.model_dump(mode="json"),
            "node_status_counts": dict(node_status_counts),
            "event_type_counts": dict(event_counts),
            "graph_event_counts": dict(event_counts),
        }

    def _core_metrics(
        self, run_id: str, view: _CoreView, event_counts: Counter[str]
    ) -> dict[str, object]:
        state, turn, status = view
        return {
            "run_id": run_id,
            "mode": "core",
            "status": status,
            "turn": turn,
            "counts": {
                "nodes": 0,
                "subagents": 0,
                "completed_nodes": 0,
                "failed_nodes": 1 if status == "failed" else 0,
                "artifacts": self.agent_os.count_artifacts(run_id),
                "gates": 0,
                "tool_calls": len(state.tool_call_ids),
            },
            "tool_call_count": len(state.tool_call_ids),
            "usage": {"tokens": 0, "cost": 0.0, "duration_seconds": 0.0},
            "node_status_counts": {},
            "event_type_counts": dict(event_counts),
            "graph_event_counts": {},
        }

    def thread_metrics(
        self,
        run_id: str,
        thread_id: str,
        *,
        user_id: str | None = None,
        tenant_id: str | None = None,
    ) -> dict[str, object]:
        self._assert_run_scope(run_id, user_id=user_id, tenant_id=tenant_id)
        holding_reports = self._fund_holding_reports
        if holding_reports is not None and holding_reports.is_batch(run_id):
            payload = holding_reports.metrics(
                run_id, user_id=user_id, tenant_id=tenant_id
            )
            payload.update({"thread_id": thread_id, "scope": "fund_holding_batch"})
            return payload
        detail = self.agent_os.inspect_run(run_id)
        if detail.get("mode") == "core":
            state = MainAgentState.model_validate(detail["snapshot"])
            if thread_id != state.thread_id:
                raise KeyError(f"thread not found: {thread_id}")
            payload = self.metrics(run_id, user_id=user_id, tenant_id=tenant_id)
            payload.update(
                {
                    "thread_id": thread_id,
                    "scope": "core_agent_loop",
                    "scope_thread_ids": [thread_id],
                }
            )
            return payload
        snapshot = self._snapshot(run_id)
        if thread_id != snapshot.thread_id:
            raise KeyError(f"thread not found: {thread_id}")
        payload = self.metrics(run_id, user_id=user_id, tenant_id=tenant_id)
        payload.update(
            {
                "thread_id": thread_id,
                "scope": "execution_graph",
                "scope_thread_ids": [thread_id],
            }
        )
        return payload

    def subagent(
        self,
        run_id: str,
        invocation_id: str,
        *,
        user_id: str | None = None,
        tenant_id: str | None = None,
    ) -> dict[str, object]:
        self._assert_run_scope(run_id, user_id=user_id, tenant_id=tenant_id)
        detail = self.agent_os.inspect_run(run_id)
        if detail.get("mode") == "core":
            raise KeyError(f"subagent node not found: {invocation_id}")
        snapshot = self._snapshot(run_id)
        node = next(
            (node for node in snapshot.graph.nodes if node.node_id == invocation_id),
            None,
        )
        if node is None or node.node_kind != "subagent":
            raise KeyError(f"subagent node not found: {invocation_id}")
        state = snapshot.node_states[invocation_id]
        events = [
            event
            for event in self._execution_events(run_id)
            if str(event.get("node_id") or "") == invocation_id
        ]
        return {
            "run_id": run_id,
            "invocation_id": invocation_id,
            "node_id": node.node_id,
            "executor": node.executor,
            "capability": node.capability,
            "status": state.status,
            "attempt_count": state.attempt_count,
            "input_artifact_ids": list(state.input_artifact_ids),
            "output_artifact_ids": list(state.output_artifact_ids),
            "error": state.error,
            "events": events,
        }
