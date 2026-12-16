from __future__ import annotations

from datetime import timedelta
from pathlib import Path
from typing import NamedTuple

from research_system.common.timeutil import utc_now
from research_system.runtime.core.id_utils import generate_ulid
from research_system.runtime.storage.jsonl import (
    append_jsonl,
    read_json,
    read_jsonl,
    write_json,
)
from research_system.runtime.turn_control import TurnControl, latest_event
from research_system.schemas.protocol import (
    RequestEnvelope,
)
from research_system.schemas.state_machine import (
    RUN_TERMINAL_STATUSES,
)
from research_system.schemas.turn_runtime import (
    TurnConfig,
    TurnSnapshot,
)


class TurnRecovery(TurnControl):
    def _load_or_create_turn(
        self,
        *,
        request: RequestEnvelope,
        run_id: str,
        thread_id: str,
        config: TurnConfig,
    ) -> tuple[TurnSnapshot, bool]:
        root = self.run_store.load_run_paths(run_id).root
        config_hash = self._config_hash(config)
        turn = self._read_persisted_turn(root)
        if turn is not None:
            if turn.request_id != request.request_id:
                raise ValueError(f"Turn already belongs to another request: {run_id}")
            stored_request = read_json(root / "request.json")
            if isinstance(stored_request, dict):
                for field, current_value in (
                    ("user_id", request.user_id),
                    ("tenant_id", request.tenant_id),
                ):
                    stored_value = stored_request.get(field)
                    if stored_value not in (None, "") and current_value != stored_value:
                        raise PermissionError(
                            f"Turn {field} scope does not match: {run_id}"
                        )
            if turn.config_hash and turn.config_hash != config_hash:
                raise ValueError(
                    f"Turn configuration changed during recovery: {run_id}"
                )
            if turn.execution_mode != config.execution_mode:
                raise ValueError(
                    f"Turn execution mode changed during recovery: {run_id}"
                )
            turn = turn.model_copy(
                update={
                    "thread_id": turn.thread_id or thread_id,
                    "user_id": turn.user_id or request.user_id,
                    "tenant_id": turn.tenant_id or request.tenant_id,
                    "config_hash": turn.config_hash or config_hash,
                    "updated_at": utc_now(),
                }
            )
            self._persist_turn(turn)
            return turn, False
        initial_sequence, event_id = latest_event(
            read_jsonl(root / "execution_events.jsonl")
        )
        turn = TurnSnapshot(
            turn_id=generate_ulid(),
            run_id=run_id,
            thread_id=thread_id,
            request_id=request.request_id,
            user_id=request.user_id,
            tenant_id=request.tenant_id,
            task_type=config.task_type,
            execution_mode=config.execution_mode,
            config=config,
            config_hash=config_hash,
            task_selection=config.selection,
            sequence=initial_sequence,
            last_event_id=event_id,
        )
        self._persist_turn(turn)
        return turn, True

    @staticmethod
    def _read_persisted_turn(root: Path) -> TurnSnapshot | None:
        payload = read_json(root / "turn_state.json")
        return (
            TurnSnapshot.model_validate(payload) if isinstance(payload, dict) else None
        )

    def _create_recovery_continuation(
        self,
        turn: TurnSnapshot,
        *,
        request: RequestEnvelope,
        config: TurnConfig,
    ) -> TurnSnapshot:
        """Create a new logical Turn under the same Run for terminal recovery.

        Terminal Turns are immutable from a lifecycle perspective.  The
        latest ``turn_state.json`` becomes the active continuation, while the
        original terminal snapshot remains in ``turn_history.jsonl`` and in
        the canonical event stream.  This preserves one Run boundary without
        pretending that ``timed_out -> running`` was a legal transition.
        """
        if turn.status not in {"timed_out", "failed", "cancelled"}:
            raise ValueError(f"Turn is not recoverable: {turn.status}")
        root = self.run_store.load_run_paths(turn.run_id).root
        operation_id = f"recovery:{turn.turn_id}"
        continuation_turn_id, continuation = _archive_terminal_turn(
            root, turn, operation_id
        )
        timeout = self._effective_timeout_seconds(config)
        deadline_at = (
            utc_now() + timedelta(seconds=float(timeout))
            if timeout is not None
            else None
        )
        new_turn = TurnSnapshot(
            turn_id=continuation_turn_id,
            run_id=turn.run_id,
            thread_id=turn.thread_id,
            request_id=request.request_id,
            user_id=request.user_id,
            tenant_id=request.tenant_id,
            parent_turn_id=turn.turn_id,
            relation="continuation",
            task_type=turn.task_type,
            execution_mode=turn.execution_mode,
            status="paused",
            config=config,
            config_hash=turn.config_hash or self._config_hash(config),
            task_selection=turn.task_selection,
            child_turns=list(turn.child_turns),
            usage=dict(turn.usage),
            sequence=turn.sequence,
            task_state_ref=turn.task_state_ref,
            graph_state_ref=turn.graph_state_ref,
            error=None,
            deadline_at=deadline_at,
        )
        self._persist_turn(new_turn)
        task_payload = read_json(root / "task_state.json")
        if isinstance(task_payload, dict):
            write_json(
                root / "task_state.json",
                {
                    **task_payload,
                    "continuation": continuation,
                    "updated_at": utc_now().isoformat(),
                },
            )
        return self._append_snapshot_event(
            new_turn,
            "turn_recovery_continuation_created",
            operation_id=operation_id,
            parent_turn_id=turn.turn_id,
            parent_status=turn.status,
            continuation_turn_id=continuation_turn_id,
        )

    def _ensure_turn_deadline(
        self, turn: TurnSnapshot, config: TurnConfig
    ) -> TurnSnapshot:
        if turn.deadline_at is not None:
            return turn
        timeout = self._effective_timeout_seconds(config)
        if timeout is None:
            return turn
        updated = turn.model_copy(
            update={
                "deadline_at": utc_now() + timedelta(seconds=float(timeout)),
                "updated_at": utc_now(),
            }
        )
        self._persist_turn(updated)
        return updated

    def _effective_timeout_seconds(self, config: TurnConfig) -> float | None:
        if config.deadline_policy == "unbounded":
            return None
        if config.timeout_seconds is not None:
            return float(config.timeout_seconds)
        return float(self.timeout_seconds) if self.timeout_seconds is not None else None

    def _prepare_turn(
        self,
        request: RequestEnvelope,
        run_id: str,
        thread_id: str,
        config: TurnConfig,
        recover: bool,
        resume: bool,
        is_graph_rerun: bool,
    ) -> TurnStart:
        turn, created = self._load_or_create_turn(
            request=request,
            run_id=run_id,
            thread_id=thread_id,
            config=config,
        )
        turn = self._ensure_turn_deadline(turn, config)
        config = turn.config
        recovery_continuation = False
        if recover and turn.status in {"timed_out", "failed", "cancelled"}:
            turn = self._create_recovery_continuation(
                turn,
                request=request,
                config=config,
            )
            recovery_continuation = True
            resume = True
        if (
            turn.status in RUN_TERMINAL_STATUSES
            and turn.status not in {"gated", "completed_partial"}
            and not is_graph_rerun
        ):
            raise ValueError(
                f"Turn is already terminal and cannot be resumed: {turn.status}"
            )
        recovered_running = turn.status == "running" and resume
        if turn.status == "running" and not recovered_running:
            raise ValueError(f"Turn is already running: {run_id}")
        if recovered_running:
            # A persisted running state can outlive its process. Explicit
            # recovery reopens it through the legal paused -> running path;
            # the caller must coordinate any live worker lease before doing so.
            turn = turn.model_copy(
                update={
                    "status": "paused",
                    "error": "recovered_after_worker_restart",
                    "updated_at": utc_now(),
                }
            )
            self._persist_turn(turn)
        return TurnStart(
            turn, created, resume, recovery_continuation, recovered_running
        )


class TurnStart(NamedTuple):
    turn: TurnSnapshot
    created: bool
    resume: bool
    recovery_continuation: bool
    recovered_running: bool


def _archive_terminal_turn(
    root: Path, turn: TurnSnapshot, operation_id: str
) -> tuple[str, dict[str, str]]:
    history = read_jsonl(root / "turn_history.jsonl")
    prior = next(
        (
            item
            for item in history
            if isinstance(item, dict) and item.get("operation_id") == operation_id
        ),
        None,
    )
    continuation_turn_id = str(
        (prior.get("continuation_turn_id") if prior is not None else None)
        or generate_ulid()
    )
    continuation = {
        "source": "recovery",
        "operation_id": operation_id,
        "parent_turn_id": turn.turn_id,
        "parent_status": turn.status,
        "continuation_turn_id": continuation_turn_id,
    }
    if prior is None:
        append_jsonl(
            root / "turn_history.jsonl",
            {
                "kind": "terminal_turn_snapshot",
                "operation_id": operation_id,
                "continuation_turn_id": continuation_turn_id,
                "turn": turn.model_dump(mode="json"),
                "created_at": utc_now().isoformat(),
            },
        )
    return continuation_turn_id, continuation
