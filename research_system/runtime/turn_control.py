from __future__ import annotations

import hashlib
import json
import os
from collections.abc import Callable, Iterator, Mapping
from contextlib import ExitStack, contextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path
from threading import RLock, get_ident
from time import monotonic
from typing import Any, Literal, cast

from research_system.common.records import parse_required_record
from research_system.common.timeutil import utc_now
from research_system.runtime.core.id_utils import generate_ulid
from research_system.runtime.core.time_utils import parse_utc_datetime
from research_system.runtime.event_store import (
    append_canonical_event,
    record_runtime_failure,
)
from research_system.runtime.storage.jsonl import (
    read_json,
    read_jsonl,
    write_json,
)
from research_system.runtime.storage.runs.run_store import (
    RunStore,
)
from research_system.runtime.turn_context import TurnContext
from research_system.schemas.events import EventEnvelope
from research_system.schemas.state_machine import (
    RUN_TERMINAL_STATUSES,
    transition_status,
)
from research_system.schemas.turn_runtime import (
    TaskOutcome,
    TurnConfig,
    TurnSnapshot,
)


@contextmanager
def isolate_turn_task(
    operation: Literal["turn.child", "turn.event_callback"],
    on_failure: Callable[[Exception], None] | None,
) -> Iterator[None]:
    """Keep optional observers and child failures from replacing the parent result."""
    try:
        yield
    except Exception as exc:  # noqa: BLE001 - A callback may fail independently and a failed child must still publish its terminal state.
        record_runtime_failure(operation, exc)
        if on_failure is not None:
            on_failure(exc)


def event_sequence(event: Mapping[str, object]) -> int:
    # Historical streams can contain either numbers or decimal strings.
    return int(cast(str | int, event.get("sequence") or 0))


def latest_event(events: list[dict[str, object]]) -> tuple[int, str | None]:
    latest = max(events, key=event_sequence, default={})
    return event_sequence(latest), str(latest.get("event_id") or "").strip() or None


def read_turn(root: Path, run_id: str) -> TurnSnapshot:
    payload = read_json(root / "turn_state.json")
    return parse_turn(payload, f"Turn state is missing: {run_id}")


def parse_turn(payload: object, missing: str) -> TurnSnapshot:
    if isinstance(payload, dict):
        return TurnSnapshot.model_validate(payload)
    raise ValueError(missing)


class TurnControl:
    run_store: RunStore
    timeout_seconds: float | None
    _execution_locks: dict[str, RLock]
    _execution_lock_guard: RLock

    def _lock_for_run(self, run_id: str) -> RLock:
        with self._execution_lock_guard:
            return self._execution_locks.setdefault(run_id, RLock())

    def _finish_turn(self, context: TurnContext, outcome: TaskOutcome) -> None:
        target = self._normalize_status(outcome.status)
        context.turn = context.turn.model_copy(
            update={
                "status": self._transition_status(context.turn.status, target),
                "graph_state_ref": outcome.graph_state_ref,
                "task_state_ref": str(context.root / "task_state.json"),
                "task_selection": context.turn.task_selection,
                "updated_at": utc_now(),
                "error": outcome.error,
            }
        )
        self._persist_turn(context.turn)

    @staticmethod
    def _monotonic_deadline(deadline_at: datetime | None) -> float | None:
        if deadline_at is None:
            return None
        remaining = (deadline_at - utc_now()).total_seconds()
        return monotonic() + max(0.0, remaining)

    @staticmethod
    def _transition_status(current: str, target: str) -> str:
        if current == target:
            return target
        return transition_status(scope="run", current=current, target=target)

    def _set_status(self, context: TurnContext, target: str) -> None:
        current = context.turn.status
        if current == target:
            return
        new_status = self._transition_status(current, target)
        context.turn = context.turn.model_copy(
            update={"status": new_status, "updated_at": utc_now()}
        )
        self._persist_turn(context.turn)

    @staticmethod
    def _normalize_status(status: str) -> str:
        return "paused" if status == "running" else status

    @staticmethod
    def _completion_event(status: str) -> str:
        return {
            "completed": "turn_completed",
            "completed_partial": "turn_completed_partial",
            "gated": "turn_gated",
            "paused": "turn_paused",
            "waiting_approval": "turn_waiting_approval",
            "cancelled": "turn_cancelled",
            "timed_out": "turn_timed_out",
        }.get(status, "turn_finished")

    def _persist_turn(self, turn: TurnSnapshot) -> None:
        root = self.run_store.load_run_paths(turn.run_id).root
        payload = turn.model_dump(mode="json")
        write_json(root / "turn_state.json", payload)

    @contextmanager
    def _execution_lease(self, run_id: str) -> Iterator[None]:
        """Claim a filesystem lease so another worker cannot advance the Run."""
        root = self.run_store.load_run_paths(run_id).root
        lease_path = root / "turn_worker_lease.json"
        now = datetime.now(UTC)
        existing = read_json(lease_path)
        if lease_path.exists():
            existing = parse_required_record(existing, lambda: ValueError(f"Turn execution lease is unreadable: {run_id}"))
            expires_at = parse_utc_datetime(existing.get("expires_at"))
            if expires_at is not None and expires_at > now:
                raise ValueError(
                    f"Turn is already being executed by another worker: {run_id}"
                )
            lease_path.unlink(missing_ok=True)

        owner = f"{os.getpid()}:{get_ident()}:{generate_ulid()}"
        expires_at = now + timedelta(seconds=self._lease_seconds())
        payload = {
            "owner": owner,
            "run_id": run_id,
            "claimed_at": now.isoformat(),
            "expires_at": expires_at.isoformat(),
        }
        try:
            descriptor = os.open(
                lease_path,
                os.O_CREAT | os.O_EXCL | os.O_WRONLY,
            )
        except FileExistsError as exc:
            raise ValueError(
                f"Turn is already being executed by another worker: {run_id}"
            ) from exc
        with ExitStack() as incomplete:
            incomplete.callback(lease_path.unlink, missing_ok=True)
            with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
                json.dump(payload, handle, ensure_ascii=True, indent=2)
                handle.write("\n")
            incomplete.pop_all()
        try:
            yield
        finally:
            persisted = read_json(lease_path)
            if isinstance(persisted, dict) and persisted.get("owner") == owner:
                lease_path.unlink(missing_ok=True)

    def _lease_seconds(self) -> int:
        timeout = float(self.timeout_seconds or 300.0)
        return max(120, int(timeout * 2) + 60)

    def _sync_event_cursor(self, context: TurnContext) -> None:
        root = self.run_store.load_run_paths(context.run_id).root
        events = read_jsonl(root / "execution_events.jsonl")
        latest_sequence, event_id = latest_event(events)
        if latest_sequence <= context.turn.sequence:
            return
        context.turn = context.turn.model_copy(
            update={
                "sequence": latest_sequence,
                "last_event_id": event_id,
                "updated_at": utc_now(),
            }
        )
        self._persist_turn(context.turn)

    @staticmethod
    def _config_hash(config: TurnConfig) -> str:
        payload = json.dumps(
            config.model_dump(mode="json"),
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
        ).encode("utf-8")
        return hashlib.sha256(payload).hexdigest()

    def _prepare_resume_control(self, context: TurnContext) -> None:
        """Consume a prior pause request while preserving a pending cancel.

        A pause request is a safe-point instruction. Once a caller explicitly
        resumes a paused Turn, that instruction has been consumed. A cancel
        request remains authoritative until a Task reaches the cancelled
        state, including when it was issued while the Turn was paused.
        """
        if not context.resume:
            return
        control_path = context.root / "execution_control.json"
        control = read_json(control_path)
        if not (
            isinstance(control, dict)
            and control.get("pause_requested")
            and not control.get("cancel_requested")
        ):
            return
        write_json(
            control_path,
            {
                **control,
                "pause_requested": False,
                "status": "consumed",
                "consumed_action": "pause",
                "consumed_at": utc_now().isoformat(),
                "updated_at": utc_now().isoformat(),
            },
        )
        self._emit(
            context,
            "turn_control_consumed",
            actor="turn_runner.resume",
            action="pause",
            status="consumed",
        )

    def pause(self, run_id: str, *, reason: str = "pause requested") -> TurnSnapshot:
        return self._request_control(run_id, "pause", reason)

    def cancel(self, run_id: str, *, reason: str = "cancel requested") -> TurnSnapshot:
        return self._request_control(run_id, "cancel", reason)

    def _request_control(self, run_id: str, action: str, reason: str) -> TurnSnapshot:
        if action not in {"pause", "cancel"}:
            raise ValueError(f"unsupported Turn control action: {action}")
        root = self.run_store.load_run_paths(run_id).root
        turn = read_turn(root, run_id)
        if turn.status in RUN_TERMINAL_STATUSES:
            return turn
        control = read_json(root / "execution_control.json")
        cancel_already_requested = bool(
            isinstance(control, dict) and control.get("cancel_requested")
        )
        cancel_requested = cancel_already_requested or action == "cancel"
        pause_requested = action == "pause" and not cancel_requested
        write_json(
            root / "execution_control.json",
            {
                "run_id": turn.run_id,
                "turn_id": turn.turn_id,
                "request_id": turn.request_id,
                "actor": "turn_runner.api",
                "status": "requested",
                "pause_requested": pause_requested,
                "cancel_requested": cancel_requested,
                "reason": reason,
                "requested_at": utc_now().isoformat(),
                "expires_at": turn.deadline_at.isoformat()
                if turn.deadline_at
                else None,
            },
        )
        self._append_snapshot_event(
            turn,
            "turn_control_requested",
            action=action,
            reason=reason,
            actor="turn_runner.api",
            status="requested",
            effective_action=("cancel" if cancel_requested else action),
            cancel_request_preserved=cancel_already_requested,
            expires_at=turn.deadline_at.isoformat() if turn.deadline_at else None,
        )
        return self._load_turn(run_id)

    def _load_turn(self, run_id: str) -> TurnSnapshot:
        root = self.run_store.load_run_paths(run_id).root
        return read_turn(root, run_id)

    def _append_snapshot_event(
        self,
        turn: TurnSnapshot,
        event_type: str,
        *,
        actor: str = "turn_runner",
        **payload: Any,
    ) -> TurnSnapshot:
        root = self.run_store.load_run_paths(turn.run_id).root
        event = EventEnvelope.model_validate(
            {
                "event_type": event_type,
                "run_id": turn.run_id,
                "thread_id": turn.thread_id,
                "request_id": turn.request_id,
                "user_id": turn.user_id,
                "tenant_id": turn.tenant_id,
                "turn_id": turn.turn_id,
                "task_type": turn.task_type,
                "execution_mode": turn.execution_mode,
                "sequence": 0,
                "actor": actor,
                "payload": payload,
            }
        ).model_dump(mode="json")
        event = append_canonical_event(root / "execution_events.jsonl", event)
        turn = turn.model_copy(
            update={
                "sequence": event["sequence"],
                "last_event_id": event["event_id"],
                "updated_at": utc_now(),
            }
        )
        self._persist_turn(turn)
        return turn

    def _event_observer(
        self,
        context: TurnContext,
        external_callback: Callable[[dict[str, Any]], None] | None,
    ) -> Callable[[dict[str, Any]], None]:
        def observe(event: dict[str, Any]) -> None:
            sequence = event_sequence(event)
            next_sequence = (
                sequence
                if sequence > context.turn.sequence
                else context.turn.sequence + 1
                if sequence == 0
                else context.turn.sequence
            )
            context.turn = context.turn.model_copy(
                update={
                    "sequence": next_sequence,
                    "last_event_id": str(event.get("event_id") or "").strip() or None,
                    "updated_at": utc_now(),
                }
            )
            self._persist_turn(context.turn)
            if external_callback is not None:
                with isolate_turn_task("turn.event_callback", None):
                    external_callback(event)

        return observe

    def _emit(self, context: TurnContext, event_type: str, **payload: Any) -> None:
        root = self.run_store.load_run_paths(context.run_id).root
        event = EventEnvelope.model_validate(
            {
                "event_type": event_type,
                "run_id": context.run_id,
                "thread_id": context.thread_id,
                "request_id": context.request.request_id,
                "turn_id": context.turn.turn_id,
                "tenant_id": context.request.tenant_id,
                "user_id": context.request.user_id,
                "sequence": 0,
                "task_type": str(payload["task_type"])
                if payload.get("task_type")
                else None,
                "execution_mode": str(payload["execution_mode"])
                if payload.get("execution_mode")
                else None,
                "actor": "turn_runner",
                "payload": payload,
            }
        ).model_dump(mode="json")
        event = append_canonical_event(root / "execution_events.jsonl", event)
        context.turn = context.turn.model_copy(
            update={
                "sequence": event["sequence"],
                "last_event_id": event["event_id"],
                "updated_at": utc_now(),
            }
        )
        self._persist_turn(context.turn)
        if context.event_callback is not None:
            with isolate_turn_task("turn.event_callback", None):
                context.event_callback(event)

    def _append_child_event(
        self,
        parent_turn: TurnSnapshot,
        child_turn: TurnSnapshot,
        event_type: str,
        *,
        source_event: dict[str, object],
    ) -> TurnSnapshot:
        """Project a child event into the parent Run's canonical event stream."""
        root = self.run_store.load_run_paths(parent_turn.run_id).root
        source = source_event
        details = source.get("payload")
        payload = details if isinstance(details, dict) else {}
        child_id = child_turn.turn_id
        child_thread_id = child_turn.thread_id or parent_turn.thread_id
        event = EventEnvelope.model_validate(
            {
                "event_type": event_type,
                "run_id": parent_turn.run_id,
                "thread_id": child_thread_id,
                "request_id": child_turn.request_id or parent_turn.request_id,
                "user_id": child_turn.user_id or parent_turn.user_id,
                "tenant_id": child_turn.tenant_id or parent_turn.tenant_id,
                "turn_id": child_id,
                "parent_turn_id": parent_turn.turn_id,
                "task_type": "regular",
                "execution_mode": "core",
                "sequence": 0,
                "actor": "child_turn",
                "payload": {
                    **payload,
                    "child_event_type": str(source.get("event_type") or event_type),
                    "child_turn_id": child_id,
                    "child_thread_id": child_thread_id,
                    **{
                        key: value
                        for key, value in source.items()
                        if key not in {"payload", "event_type"}
                    },
                },
            }
        ).model_dump(mode="json")
        event = append_canonical_event(root / "execution_events.jsonl", event)
        updated = parent_turn.model_copy(
            update={
                "sequence": event["sequence"],
                "last_event_id": event["event_id"],
                "updated_at": utc_now(),
            }
        )
        self._persist_turn(updated)
        return updated

    def _record_child_event(
        self,
        *,
        child_root: Path,
        child_turn: TurnSnapshot,
        event_type: str,
        source_event: dict[str, object],
    ) -> tuple[TurnSnapshot, dict[str, object]]:
        """Persist a ChildTurn-local event and advance its own cursor."""
        events_path = child_root / "execution_events.jsonl"
        source_event_id = str(source_event.get("event_id") or "").strip()
        existing = read_jsonl(events_path)
        if source_event_id:
            existing_event = next(
                (
                    item
                    for item in existing
                    if str(item.get("event_id") or "") == source_event_id
                ),
                None,
            )
            if existing_event is not None:
                sequence = int(
                    cast(
                        str | int, existing_event.get("sequence") or child_turn.sequence
                    )
                )
                updated = child_turn.model_copy(
                    update={
                        "sequence": max(child_turn.sequence, sequence),
                        "last_event_id": source_event_id,
                        "updated_at": utc_now(),
                    }
                )
                write_json(
                    child_root / "turn_state.json", updated.model_dump(mode="json")
                )
                return updated, existing_event

        payload = source_event.get("payload")
        event = EventEnvelope.model_validate(
            {
                "event_id": source_event_id or generate_ulid(),
                "event_type": event_type,
                "run_id": child_turn.run_id,
                "thread_id": child_turn.thread_id,
                "request_id": child_turn.request_id,
                "user_id": child_turn.user_id,
                "tenant_id": child_turn.tenant_id,
                "turn_id": child_turn.turn_id,
                "task_type": child_turn.task_type,
                "execution_mode": child_turn.execution_mode,
                "parent_turn_id": str(source_event.get("parent_turn_id") or "").strip()
                or None,
                "sequence": child_turn.sequence + 1,
                "actor": str(source_event.get("actor") or "child_turn"),
                "node_id": source_event.get("node_id"),
                "operation_id": source_event.get("operation_id"),
                "payload": dict(payload)
                if isinstance(payload, dict)
                else {
                    key: value
                    for key, value in source_event.items()
                    if key not in _CHILD_EVENT_FIELDS
                },
            }
        ).model_dump(mode="json")
        event = append_canonical_event(events_path, event)
        updated = child_turn.model_copy(
            update={
                "sequence": event["sequence"],
                "last_event_id": event["event_id"],
                "updated_at": utc_now(),
            }
        )
        write_json(child_root / "turn_state.json", updated.model_dump(mode="json"))
        return updated, event


_CHILD_EVENT_FIELDS = frozenset(
    {
        "event_id",
        "event_type",
        "created_at",
        "run_id",
        "thread_id",
        "request_id",
        "turn_id",
        "sequence",
        "actor",
        "node_id",
        "operation_id",
    }
)
