"""Build responses from durable artifacts and persist the matching run and agent states."""

from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path
from typing import cast

from research_system.runtime.agent_inspection import RunInspection
from research_system.runtime.agent_requests import read_run_fields
from research_system.runtime.execution.core.graph_runner import ExecutionGraphRunner
from research_system.runtime.presentation.display import (
    localize_runtime_error,
    runtime_status_message,
)
from research_system.runtime.storage.jsonl import read_json, write_json
from research_system.schemas.core_runtime import (
    CoreRunStatus,
    MainAgentRunResult,
    MainAgentState,
)
from research_system.schemas.execution_graph import ExecutionGraph
from research_system.schemas.execution_runtime import (
    ExecutionRunResult,
    ExecutionRunSnapshot,
)
from research_system.schemas.protocol import (
    ProgressState,
    RequestEnvelope,
    ResponseEnvelope,
)


def _clarification(
    question: str | None, missing_fields: list[str]
) -> dict[str, object] | None:
    return (
        {"question": question, "missing_fields": list(missing_fields)}
        if question
        else None
    )


def _graph_progress(snapshot: ExecutionRunSnapshot, status: str) -> ProgressState:
    return ProgressState(
        current_phase="execution_graph",
        active_agent="main_agent",
        latest_event=f"graph_run_{snapshot.status}",
        status_message=runtime_status_message(snapshot.status),
        percent=100
        if status
        in {
            "completed",
            "completed_partial",
            "failed",
            "cancelled",
            "timed_out",
            "gated",
        }
        else 0,
    )


def _graph_message(
    snapshot: ExecutionRunSnapshot,
    final_artifacts: list[dict[str, object]],
    status: str,
) -> tuple[str, str]:
    assistant_content = next(
        (
            content
            for artifact in reversed(final_artifacts)
            if artifact.get("artifact_type") == "assistant_message"
            and isinstance(content := artifact.get("content"), dict)
        ),
        None,
    )
    delivery_status = (
        str(assistant_content.get("delivery_status") or snapshot.status)
        if assistant_content
        else str(snapshot.status)
    )
    message = (
        str(assistant_content.get("message") or "").strip() if assistant_content else ""
    )
    if not message:
        message = next(
            (
                str(content["conclusion"])
                for artifact in final_artifacts
                if isinstance(content := artifact.get("content"), dict)
                and content.get("conclusion")
            ),
            f"Agent OS run {snapshot.status}",
        )
    if snapshot.clarification_question:
        message = snapshot.clarification_question
    elif status not in {"completed", "completed_partial"}:
        message = localize_runtime_error(
            message,
            fallback=runtime_status_message(status),
        )

    return delivery_status, message


class RunDelivery(RunInspection):
    def _response_from_graph(
        self,
        request: RequestEnvelope,
        result: ExecutionRunResult,
    ) -> ResponseEnvelope:
        snapshot = result.snapshot
        status = (
            "needs_clarification"
            if snapshot.clarification_question
            else snapshot.status
        )
        artifacts = self.inspect_run(snapshot.run_id)["artifacts"]
        final_ids = set(result.final_artifact_ids)
        turn_payload = read_run_fields(
            self.run_store.load_run_paths(snapshot.run_id).root / "turn_state.json"
        )
        final_artifacts = [
            artifact
            for artifact in artifacts
            if artifact.get("artifact_id") in final_ids
            or artifact.get("artifact_type") == "assistant_message"
        ]
        delivery_status, message = _graph_message(snapshot, final_artifacts, status)
        return ResponseEnvelope.model_validate(
            {
                "mode": "graph",
                "request_id": snapshot.request_id,
                "run_id": snapshot.run_id,
                # Graph may use an internal planning thread, but the externally
                # visible response belongs to the canonical Root Turn thread.
                "thread_id": str(turn_payload.get("thread_id") or snapshot.thread_id),
                "turn_id": str(turn_payload.get("turn_id") or "") or None,
                "task_type": str(turn_payload.get("task_type") or "regular"),
                "intent": str(
                    snapshot.graph.metadata.get("intent") or request.intent or ""
                ),
                "status": status,
                "message": message,
                "clarification": _clarification(
                    snapshot.clarification_question, snapshot.missing_fields
                ),
                "progress": _graph_progress(snapshot, status),
                "result": {
                    "protocol": "agent_os",
                    "mode": "graph",
                    "graph_id": snapshot.graph.graph_id,
                    "graph_revision": snapshot.graph.revision,
                    "artifact_ids": list(result.artifact_ids),
                    "final_artifact_ids": list(result.final_artifact_ids),
                    "pending_approval_ids": list(snapshot.pending_approval_ids),
                    "tool_call_count": snapshot.tool_call_count,
                    "delivery_status": delivery_status,
                    "synthesis_unavailable": delivery_status == "synthesis_unavailable",
                    "turn_id": str(turn_payload.get("turn_id") or "") or None,
                },
                "artifacts": final_artifacts,
                "artifact_ids": list(result.artifact_ids),
                "final_artifact_ids": list(result.final_artifact_ids),
                "pending_approval_ids": list(snapshot.pending_approval_ids),
                "continuation": read_run_fields(
                    self.run_store.load_run_paths(snapshot.run_id).root
                    / "task_state.json"
                ).get("continuation"),
            }
        )

    def _response_from_core(
        self,
        request: RequestEnvelope,
        result: MainAgentRunResult,
    ) -> ResponseEnvelope:
        artifacts = self.inspect_run(result.run_id)["artifacts"]
        turn_payload = read_run_fields(
            self.run_store.load_run_paths(result.run_id).root / "turn_state.json"
        )
        response_status = (
            "needs_clarification" if result.clarification_question else result.status
        )
        selected = set(result.artifact_ids)
        response_message = result.message
        if (
            result.status not in {"completed", "completed_partial"}
            and not result.clarification_question
        ):
            response_message = localize_runtime_error(
                result.message,
                fallback=runtime_status_message(
                    result.status, subject="Main Agent 运行"
                ),
            )
        return ResponseEnvelope.model_validate(
            {
                "mode": result.mode,
                "request_id": result.request_id,
                "run_id": result.run_id,
                "thread_id": result.thread_id,
                "turn_id": str(turn_payload.get("turn_id") or "") or None,
                "task_type": str(turn_payload.get("task_type") or "regular"),
                "intent": result.intent,
                "status": response_status,
                "message": response_message,
                "clarification": _clarification(
                    result.clarification_question, result.missing_fields
                ),
                "progress": ProgressState(
                    current_phase=f"{result.mode}_agent_loop",
                    active_agent="main_agent",
                    latest_event=f"main_agent_{result.status}",
                    status_message=runtime_status_message(
                        result.status, subject=f"Main Agent {result.mode} loop "
                    ),
                    percent=100
                    if result.status in {"completed", "failed", "cancelled"}
                    else 0,
                ),
                "result": {
                    "protocol": "agent_os",
                    "mode": result.mode,
                    "message": response_message,
                    "artifact_ids": list(result.artifact_ids),
                    "pending_approval_ids": list(result.pending_approval_ids),
                    "tool_calls": [
                        item.model_dump(mode="json") for item in result.tool_calls
                    ],
                    "clarification": _clarification(
                        result.clarification_question, result.missing_fields
                    ),
                    "turn_id": str(turn_payload.get("turn_id") or "") or None,
                    "task_selection": turn_payload.get("task_selection") or {},
                },
                "artifacts": [
                    artifact
                    for artifact in artifacts
                    if artifact.get("artifact_id") in selected
                ],
                "artifact_ids": list(result.artifact_ids),
                "pending_approval_ids": list(result.pending_approval_ids),
                "continuation": result.continuation,
            }
        )

    def _write_core_summary(self, result: MainAgentRunResult) -> None:
        root = self.run_store.load_run_paths(result.run_id).root
        summary_message = result.message
        if result.status not in {"completed", "completed_partial"}:
            summary_message = localize_runtime_error(
                result.message,
                fallback=runtime_status_message(
                    result.status, subject="Main Agent 运行"
                ),
            )
        run_state = read_run_fields(root / "run_state.json")
        run_state.update(
            {
                "run_id": result.run_id,
                "request_id": result.request_id,
                "intent": result.intent or "core.conversation.answer",
                "mode": result.mode,
                "status": result.status,
                "thread_id": result.thread_id,
            }
        )
        write_json(root / "run_state.json", run_state)
        write_json(
            root / "summary.json",
            {
                "run_id": result.run_id,
                "request_id": result.request_id,
                "intent": result.intent or "core.conversation.answer",
                "mode": result.mode,
                "status": result.status,
                "message": summary_message,
                "artifact_ids": list(result.artifact_ids),
                "tool_call_ids": [item.call_id for item in result.tool_calls],
            },
        )

    def _finalize_core_turn_response(
        self,
        request: RequestEnvelope,
        result: MainAgentRunResult,
    ) -> ResponseEnvelope:
        """Build the Core response inside TurnRunner.finalize."""
        self._write_core_summary(result)
        return self._response_from_core(request, result)

    def _write_graph_agent_state(
        self,
        root: Path,
        *,
        run_id: str,
        request: RequestEnvelope,
        thread_id: str,
        graph: ExecutionGraph,
        status: str,
    ) -> None:
        existing = read_json(root / "main_agent_state.json")
        created_at = None
        if isinstance(existing, dict):
            created_at = existing.get("created_at")
        state = MainAgentState(
            run_id=run_id,
            thread_id=thread_id,
            request_id=request.request_id,
            status=cast(CoreRunStatus, status)
            if status
            in {
                "running",
                "completed",
                "completed_partial",
                "failed",
                "cancelled",
                "paused",
                "waiting_approval",
                "gated",
                "timed_out",
            }
            else "failed",
            mode="graph",
            intent=request.intent,
            request_kind="domain_task",
            graph_id=graph.graph_id,
            graph_revision=graph.revision,
            created_at=created_at or datetime.now(UTC),
        )
        write_json(root / "main_agent_state.json", state.model_dump(mode="json"))

    def _update_graph_agent_state(self, result: ExecutionRunResult) -> None:
        root = self.run_store.load_run_paths(result.snapshot.run_id).root
        existing = read_json(root / "main_agent_state.json")
        if isinstance(existing, dict):
            state = MainAgentState.model_validate(existing).model_copy(
                update={
                    "status": result.snapshot.status,
                    "graph_id": result.snapshot.graph.graph_id,
                    "graph_revision": result.snapshot.graph.revision,
                    "artifact_ids": list(result.artifact_ids),
                    "updated_at": datetime.now(UTC),
                }
            )
            self._persist_main_agent_state(root, state)

    @staticmethod
    def _persist_main_agent_state(root: Path, state: MainAgentState) -> None:
        write_json(root / "main_agent_state.json", state.model_dump(mode="json"))

    @staticmethod
    def _mark_graph_partial_delivery(
        *, result: ExecutionRunResult, runner: ExecutionGraphRunner
    ) -> None:
        """Persist the distinction between Pack completion and final synthesis."""

        snapshot = result.snapshot
        if snapshot.status != "completed":
            return
        runner._set_run_status(snapshot, "completed_partial")
        snapshot.updated_at = datetime.now(UTC)
        runner._persist(snapshot)
        runner._emit(
            "graph_run_partial",
            status="completed_partial",
            delivery_status="synthesis_unavailable",
            reason="main_agent_synthesis_unavailable",
        )

    @staticmethod
    def _mark_graph_completed_delivery(
        *, result: ExecutionRunResult, runner: ExecutionGraphRunner
    ) -> None:
        """Promote a partial Graph after its durable delivery is repaired."""

        snapshot = result.snapshot
        if snapshot.status != "completed_partial":
            return
        runner._set_run_status(snapshot, "completed")
        snapshot.updated_at = datetime.now(UTC)
        runner._persist(snapshot)
        runner._emit(
            "graph_run_delivery_recovered",
            status="completed",
            delivery_status="completed",
            reason="main_agent_synthesis_recovered",
        )

    def _write_summary(
        self,
        result: ExecutionRunResult,
        *,
        intent: str | None = None,
    ) -> None:
        root = self.run_store.load_run_paths(result.snapshot.run_id).root
        resolved_intent = intent or f"domain:{result.snapshot.graph.domain_id}"
        run_state = read_run_fields(root / "run_state.json")
        run_state.update(
            {
                "run_id": result.snapshot.run_id,
                "request_id": result.snapshot.request_id,
                "intent": resolved_intent,
                "status": result.snapshot.status,
                "thread_id": result.snapshot.thread_id,
                "updated_at": datetime.now(UTC).isoformat(),
            }
        )
        write_json(root / "run_state.json", run_state)
        write_json(
            root / "summary.json",
            {
                "run_id": result.snapshot.run_id,
                "request_id": result.snapshot.request_id,
                "intent": resolved_intent,
                "domain_id": result.snapshot.graph.domain_id,
                "status": result.snapshot.status,
                "message": runtime_status_message(result.snapshot.status),
                "graph_id": result.snapshot.graph.graph_id,
                "graph_revision": result.snapshot.graph.revision,
                "artifact_ids": result.artifact_ids,
                "final_artifact_ids": result.final_artifact_ids,
                "gate_evaluations": [
                    gate.model_dump(mode="json")
                    for gate in result.snapshot.gate_evaluations
                ],
            },
        )
