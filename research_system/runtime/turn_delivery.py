from __future__ import annotations

from collections.abc import Callable
from pathlib import Path
from typing import Any, NamedTuple, cast

from research_system.common.timeutil import utc_now
from research_system.runtime.core.artifact_board import ArtifactBoard
from research_system.runtime.presentation.display import runtime_status_message
from research_system.runtime.storage.jsonl import (
    read_json,
    write_json,
)
from research_system.runtime.storage.runs.run_store import (
    RunStore,
)
from research_system.runtime.turn_control import parse_turn
from research_system.schemas.artifacts import (
    ArtifactRecord,
)
from research_system.schemas.protocol import (
    ProgressState,
    ResponseEnvelope,
    ResponseStatus,
)
from research_system.schemas.state_machine import (
    RUN_TERMINAL_STATUSES,
)
from research_system.schemas.turn_runtime import (
    TaskOutcome,
    TurnSnapshot,
)


class TurnDelivery:
    run_store: RunStore

    def finalize(
        self,
        *,
        outcome: TaskOutcome,
        response_factory: Callable[[Any], ResponseEnvelope],
    ) -> ResponseEnvelope:
        """Create and persist the one response owned by the root Turn."""
        response = response_factory(outcome.result)
        payload = (
            read_json(self.run_store.load_run_paths(response.run_id).turn_state)
            if response.run_id
            else None
        )
        self._validate_response_artifacts(
            response=response, outcome=outcome, turn_payload=payload
        )
        identity = _response_identity(payload)
        status, message, progress, result = _reconcile_status(response, identity.status)
        response = response.model_copy(
            update={
                "status": status,
                "message": message,
                "progress": progress,
                "turn_id": response.turn_id or identity.turn_id,
                "thread_id": response.thread_id or identity.thread_id,
                "task_type": response.task_type or identity.task_type or "regular",
                "artifact_ids": list(response.artifact_ids or outcome.artifact_ids),
                "final_artifact_ids": list(
                    response.final_artifact_ids or outcome.final_artifact_ids
                ),
                "pending_approval_ids": list(
                    response.pending_approval_ids or outcome.pending_approval_ids
                ),
                "child_turn_ids": list(
                    response.child_turn_ids
                    or outcome.child_turn_ids
                    or identity.child_turn_ids
                ),
                "continuation": response.continuation or outcome.continuation,
                "result": result,
            }
        )
        if response.result is not None:
            response = response.model_copy(
                update={
                    "result": {
                        **response.result,
                        "child_turn_ids": list(response.child_turn_ids),
                    }
                }
            )
        self._persist_response(response)
        return response

    def _validate_response_artifacts(
        self,
        *,
        response: ResponseEnvelope,
        outcome: TaskOutcome,
        turn_payload: object,
    ) -> None:
        """Validate response references at the only root response boundary."""
        run_id = str(response.run_id or "").strip()
        if not run_id:
            return
        turn = parse_turn(
            turn_payload,
            f"Turn checkpoint is missing before response finalization: {run_id}",
        )
        if response.request_id != turn.request_id:
            raise ValueError("response request_id does not match the Root Turn")
        if response.thread_id and response.thread_id != turn.thread_id:
            raise ValueError("response thread_id does not match the Root Turn")
        root = self.run_store.load_run_paths(run_id).root
        expected_user_id, expected_tenant_id = _read_request_scope(root)
        board = ArtifactBoard(root / "artifact_board.jsonl")
        records = board.list_artifacts(
            thread_id=None,
            run_id=run_id,
            include_invalidated=True,
        )
        by_id = {record.artifact_id: record for record in records}

        references = _response_references(response, outcome, turn)
        for artifact_id in sorted(references):
            record = by_id.get(artifact_id)
            if record is None:
                raise ValueError(
                    f"response references an artifact outside the current Run: {artifact_id}"
                )
            if record.run_id != run_id or record.request_id != turn.request_id:
                raise ValueError(
                    f"artifact does not belong to the current Root Turn: {artifact_id}"
                )
            if record.thread_id != turn.thread_id:
                raise ValueError(
                    f"artifact does not belong to the current Root thread: {artifact_id}"
                )
            if record.user_id not in (None, "") and record.user_id != expected_user_id:
                raise ValueError(
                    f"artifact user scope does not match the request: {artifact_id}"
                )
            if (
                record.tenant_id not in (None, "")
                and record.tenant_id != expected_tenant_id
            ):
                raise ValueError(
                    f"artifact tenant scope does not match the request: {artifact_id}"
                )
            _validate_lineage(record, by_id, turn, run_id)

    def _persist_response(self, response: ResponseEnvelope) -> None:
        if response.run_id:
            root = self.run_store.load_run_paths(response.run_id).root
            write_json(root / "response.json", response.model_dump(mode="json"))
            updated_at = utc_now().isoformat()
            run_state = read_json(root / "run_state.json")
            if not isinstance(run_state, dict):
                run_state = {}
            run_state.update(
                {
                    "run_id": response.run_id,
                    "request_id": response.request_id,
                    "intent": response.intent or run_state.get("intent"),
                    "mode": response.mode or run_state.get("mode"),
                    "status": response.status,
                    "thread_id": response.thread_id,
                    "active_turn_id": response.turn_id,
                    "updated_at": updated_at,
                }
            )
            write_json(root / "run_state.json", run_state)
            summary = read_json(root / "summary.json")
            if not isinstance(summary, dict):
                summary = {}
            summary.update(
                {
                    "run_id": response.run_id,
                    "request_id": response.request_id,
                    "intent": response.intent or summary.get("intent"),
                    "mode": response.mode or summary.get("mode"),
                    "status": response.status,
                    "message": response.message,
                    "thread_id": response.thread_id,
                    "turn_id": response.turn_id,
                    "artifact_ids": list(response.artifact_ids),
                    "final_artifact_ids": list(response.final_artifact_ids),
                }
            )
            write_json(root / "summary.json", summary)

    def reconcile_persisted_response(self, response: ResponseEnvelope) -> None:
        """Idempotently repair canonical status files from the response commit."""

        self._persist_response(response)


class _ResponseIdentity(NamedTuple):
    turn_id: str | None
    thread_id: str | None
    task_type: str | None
    status: str
    child_turn_ids: list[str]


def _response_identity(payload: object) -> _ResponseIdentity:
    if isinstance(payload, dict):
        turn_id = str(payload.get("turn_id") or "") or None
        thread_id = str(payload.get("thread_id") or "") or None
        task_type = str(payload.get("task_type") or "") or None
        children = payload.get("child_turns")
        return _ResponseIdentity(
            turn_id,
            thread_id,
            task_type,
            str(payload.get("status") or ""),
            [
                str(item.get("child_turn_id"))
                for item in children
                if isinstance(item, dict) and item.get("child_turn_id")
            ]
            if children
            else [],
        )
    return _ResponseIdentity(None, None, None, "", [])


def _read_request_scope(root: Path) -> tuple[object, object]:
    payload = read_json(root / "request.json")
    if isinstance(payload, dict):
        nested = payload.get("request")
        request = nested if isinstance(nested, dict) else payload
        return request.get("user_id"), request.get("tenant_id")
    return None, None


def _response_references(
    response: ResponseEnvelope, outcome: TaskOutcome, turn: TurnSnapshot
) -> set[str]:
    references: set[str] = set()

    def collect(payload: dict[str, Any] | None) -> None:
        if payload is None:
            return
        for key in ("artifact_ids", "final_artifact_ids", "source_artifact_ids"):
            values = payload.get(key)
            if isinstance(values, str):
                references.add(values)
            elif isinstance(values, list):
                references.update(
                    str(value).strip() for value in values if str(value).strip()
                )

    collect(response.model_dump(mode="json"))
    collect(outcome.model_dump(mode="json"))
    collect(response.result)
    for child in turn.child_turns:
        references.update(
            str(artifact_id).strip()
            for artifact_id in child.artifact_ids
            if str(artifact_id).strip()
        )
    for item in response.artifacts:
        if item.get("artifact_id"):
            references.add(str(item["artifact_id"]))
    return references


def _reconcile_status(
    response: ResponseEnvelope, persisted_status: str
) -> tuple[ResponseStatus, str, ProgressState, dict[str, object] | None]:
    response_status = response.status
    persisted_response_statuses = {
        "running",
        "paused",
        "waiting_approval",
        "gated",
        "completed",
        "completed_partial",
        "cancelled",
        "failed",
        "timed_out",
    }
    if persisted_status in persisted_response_statuses and not (
        response.status == "needs_clarification" and persisted_status == "paused"
    ):
        response_status = cast(ResponseStatus, persisted_status)
    response_message = response.message
    response_progress = response.progress
    response_result = dict(response.result) if response.result is not None else None
    if response_status != response.status:
        response_message = runtime_status_message(response_status)
        terminal_response = response_status in RUN_TERMINAL_STATUSES
        response_progress = response.progress.model_copy(
            update={
                "current_phase": "terminal" if terminal_response else response_status,
                "latest_event": f"turn_{response_status}",
                "status_message": response_message,
                "percent": 100 if terminal_response else response.progress.percent,
            }
        )
        if response_result is not None:
            for status_key in ("status", "execution_status", "delivery_status"):
                if status_key in response_result:
                    response_result[status_key] = response_status
            response_result["turn_status"] = response_status
    return response_status, response_message, response_progress, response_result


def _validate_lineage(
    record: ArtifactRecord,
    by_id: dict[str, ArtifactRecord],
    turn: TurnSnapshot,
    run_id: str,
) -> None:
    artifact_id = record.artifact_id
    for parent_id in record.parent_artifact_ids:
        parent = by_id.get(parent_id)
        if (
            parent is None
            or parent.run_id != run_id
            or parent.thread_id != turn.thread_id
        ):
            raise ValueError(
                f"artifact lineage escapes the current Root Turn: {artifact_id}->{parent_id}"
            )
    for source_ref in record.source_refs:
        source_type = str(source_ref.get("type") or "").strip()
        source_id = str(source_ref.get("id") or "").strip()
        if source_type == "artifact" and source_id not in by_id:
            raise ValueError(
                f"artifact source reference is missing from the current Run: {artifact_id}->{source_id}"
            )
        if source_type == "request" and source_id and source_id != turn.request_id:
            raise ValueError(
                f"artifact source request does not match the Root Turn: {artifact_id}"
            )
