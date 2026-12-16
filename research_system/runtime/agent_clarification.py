"""Run reservations, pending questions and their ordered pre-turn events."""

from __future__ import annotations

from collections.abc import Iterable
from datetime import UTC, datetime
from pathlib import Path
from threading import RLock
from typing import cast

from research_system.common.records import parse_optional_record
from research_system.runtime.agent_requests import (
    EventCallback,
    parse_run_document,
    read_run_fields,
)
from research_system.runtime.core.id_utils import generate_ulid
from research_system.runtime.event_store import (
    append_canonical_event,
)
from research_system.runtime.storage.jsonl import read_json, write_json
from research_system.runtime.storage.runs.run_store import (
    RunStore,
    compact_persisted_request,
)
from research_system.schemas.core_runtime import (
    MainAgentState,
    RequestIntakeDecision,
)
from research_system.schemas.events import EventEnvelope
from research_system.schemas.protocol import (
    ClarificationPayload,
    ProgressState,
    RequestEnvelope,
    ResponseEnvelope,
)


class RequestClarification:
    run_store: RunStore
    _lock: RLock
    _prepared_run_ids: set[str]

    def _clarification_path(self, run_id: str) -> Path:
        return self.run_store.load_run_paths(run_id).root / "clarification_pending.json"

    def _is_pending_clarification(self, run_id: str) -> bool:
        return parse_optional_record(read_json(self._clarification_path(run_id))) is not None

    def _merge_pending_clarification(
        self,
        request: RequestEnvelope,
        *,
        run_id: str | None,
    ) -> RequestEnvelope:
        if not run_id:
            return request
        pending = parse_optional_record(read_json(self._clarification_path(run_id)))
        if pending is None:
            return request
        paths = self.run_store.load_run_paths(run_id)
        original_payload = parse_run_document(
            read_json(paths.request), "clarification run request", run_id
        )
        original = RequestEnvelope.model_validate(original_payload)
        expected_thread = str(
            original.thread_id or pending.get("thread_id") or ""
        ).strip()
        supplied_thread = str(request.thread_id or expected_thread).strip()
        if expected_thread and supplied_thread != expected_thread:
            raise ValueError(
                f"clarification response belongs to a different thread: {run_id}"
            )
        answer = str(request.user_query or "").strip()
        if not answer:
            raise ValueError("clarification response must not be empty")
        clarification_context = {
            "type": "clarification_response",
            "run_id": run_id,
            "question": str(pending.get("question") or ""),
            "missing_fields": list(
                cast(Iterable[str], pending.get("missing_fields") or ())
            ),
            "answer": answer,
        }
        return original.model_copy(
            update={
                "thread_id": supplied_thread or None,
                "intent": request.intent or original.intent,
                "user_query": f"{original.user_query}\n\nClarification response: {answer}",
                "conversation_context": [
                    *list(original.conversation_context),
                    *list(request.conversation_context),
                    clarification_context,
                ],
                "slots": {**dict(original.slots), **dict(request.slots)},
                "constraints": {
                    **dict(original.constraints),
                    **dict(request.constraints),
                },
                "clarification_status": "resolved",
            }
        )

    def _request_clarification(
        self,
        routed_request: RequestEnvelope,
        decision: RequestIntakeDecision,
        run_id: str | None,
        effective_run_id: str,
        event_callback: EventCallback | None,
    ) -> ResponseEnvelope:
        if run_id and self._is_pending_clarification(run_id):
            return self._update_clarification_run(
                run_id=run_id,
                request=routed_request,
                decision=decision,
                event_callback=event_callback,
            )
        return self._create_clarification_run(
            request=routed_request,
            decision=decision,
            run_id=effective_run_id,
            event_callback=event_callback,
        )

    def _create_clarification_run(
        self,
        *,
        request: RequestEnvelope,
        decision: RequestIntakeDecision,
        run_id: str | None = None,
        event_callback: EventCallback | None = None,
    ) -> ResponseEnvelope:
        effective_requested_run_id = run_id or generate_ulid()
        thread_id = str(request.thread_id or f"thread_{effective_requested_run_id}")
        persisted_request = request.model_copy(update={"thread_id": thread_id})
        if run_id:
            effective_run_id = run_id
            paths = self.run_store.load_run_paths(run_id)
        else:
            effective_run_id, paths, _ = self.run_store.create_run(
                persisted_request,
                decision.intent or request.intent or "agent_os.clarification",
                run_id=effective_requested_run_id,
            )
        self._write_clarification_state(
            run_id=effective_run_id,
            request=persisted_request,
            decision=decision,
            status="needs_clarification",
        )
        self._emit_clarification_event(
            paths.root,
            event_callback,
            run_id=effective_run_id,
            request=persisted_request,
            decision=decision,
        )
        return self._clarification_response(
            run_id=effective_run_id,
            request=persisted_request,
            decision=decision,
        )

    def _update_clarification_run(
        self,
        *,
        run_id: str,
        request: RequestEnvelope,
        decision: RequestIntakeDecision,
        event_callback: EventCallback | None = None,
    ) -> ResponseEnvelope:
        paths = self.run_store.load_run_paths(run_id)
        self._write_clarification_state(
            run_id=run_id,
            request=request,
            decision=decision,
            status="needs_clarification",
        )
        self._emit_clarification_event(
            paths.root,
            event_callback,
            run_id=run_id,
            request=request,
            decision=decision,
        )
        return self._clarification_response(
            run_id=run_id, request=request, decision=decision
        )

    def _complete_clarification_run(
        self,
        *,
        run_id: str,
        request: RequestEnvelope,
        event_callback: EventCallback | None = None,
    ) -> None:
        paths = self.run_store.load_run_paths(run_id)
        pending = read_run_fields(self._clarification_path(run_id))
        event: dict[str, object] = {
            "event_type": "clarification_resolved",
            "run_id": run_id,
            "thread_id": str(request.thread_id or f"run:{run_id}"),
            "request_id": request.request_id,
            "actor": "main_agent",
            "question": pending.get("question"),
            "missing_fields": list(
                cast(Iterable[str], pending.get("missing_fields") or ())
            ),
        }
        self._append_execution_event(paths.root, event, event_callback)
        self._clarification_path(run_id).unlink(missing_ok=True)

    def _write_clarification_state(
        self,
        *,
        run_id: str,
        request: RequestEnvelope,
        decision: RequestIntakeDecision,
        status: str,
    ) -> None:
        paths = self.run_store.load_run_paths(run_id)
        question = decision.clarification_question or "请补充请求所需的信息后继续。"
        missing_fields = list(decision.missing_fields)
        write_json(
            paths.root / "clarification_pending.json",
            {
                "run_id": run_id,
                "thread_id": request.thread_id,
                "request_id": request.request_id,
                "question": question,
                "missing_fields": missing_fields,
                "updated_at": datetime.now(UTC).isoformat(),
            },
        )
        write_json(
            paths.root / "agent_os_request.json",
            {
                "run_id": run_id,
                "thread_id": request.thread_id,
                "request": compact_persisted_request(request),
                "mode": decision.recommended_mode,
                "request_intake": decision.model_dump(mode="json"),
                "clarification_pending": True,
            },
        )
        state = MainAgentState(
            run_id=run_id,
            thread_id=str(request.thread_id or ""),
            request_id=request.request_id,
            status="paused",
            mode=decision.recommended_mode,
            intent=decision.intent or request.intent,
            request_kind=decision.request_kind,
            clarification_question=question,
            missing_fields=missing_fields,
            assistant_message=question,
        )
        write_json(paths.root / "main_agent_state.json", state.model_dump(mode="json"))
        run_state = read_run_fields(paths.root / "run_state.json")
        run_state.update(
            {
                "run_id": run_id,
                "request_id": request.request_id,
                "intent": decision.intent or request.intent or "agent_os.clarification",
                "status": status,
                "thread_id": request.thread_id,
            }
        )
        write_json(paths.root / "run_state.json", run_state)
        write_json(
            paths.root / "summary.json",
            {
                "run_id": run_id,
                "request_id": request.request_id,
                "intent": decision.intent or request.intent,
                "status": "needs_clarification",
                "mode": decision.recommended_mode,
                "message": question,
                "clarification": {
                    "question": question,
                    "missing_fields": missing_fields,
                },
            },
        )

    def _emit_clarification_event(
        self,
        root: Path,
        callback: EventCallback | None,
        *,
        run_id: str,
        request: RequestEnvelope,
        decision: RequestIntakeDecision,
    ) -> None:
        event: dict[str, object] = {
            "event_type": "clarification_requested",
            "run_id": run_id,
            "thread_id": str(request.thread_id or f"run:{run_id}"),
            "request_id": request.request_id,
            "actor": "main_agent",
            "question": decision.clarification_question
            or "请补充请求所需的信息后继续。",
            "missing_fields": list(decision.missing_fields),
        }
        self._append_execution_event(root, event, callback)

    @staticmethod
    def _append_execution_event(
        root: Path,
        event: dict[str, object],
        callback: EventCallback | None = None,
    ) -> None:
        """Append a pre-Turn event without resetting the shared cursor."""
        path = root / "execution_events.jsonl"
        event["sequence"] = 0
        normalized = EventEnvelope.model_validate(event).model_dump(mode="json")
        normalized = append_canonical_event(path, normalized)
        if callback is not None:
            callback(normalized)

    def _clarification_response(
        self,
        *,
        run_id: str,
        request: RequestEnvelope,
        decision: RequestIntakeDecision,
    ) -> ResponseEnvelope:
        question = decision.clarification_question or "请补充请求所需的信息后继续。"
        missing_fields = list(decision.missing_fields)
        response = ResponseEnvelope(
            request_id=request.request_id,
            run_id=run_id,
            mode=decision.recommended_mode,
            intent=decision.intent or request.intent,
            status="needs_clarification",
            message=question,
            clarification=ClarificationPayload(
                question=question, missing_fields=missing_fields
            ),
            progress=ProgressState(
                current_phase="request_intake",
                active_agent="main_agent",
                latest_event="clarification_requested",
                status_message="RequestIntake 需要补充信息。",
                percent=0,
            ),
            result={
                "protocol": "agent_os",
                "request_intake": decision.model_dump(mode="json"),
                "clarification_pending": True,
            },
        )
        self._persist_response(response)
        return response

    def prepare_run(
        self,
        request: RequestEnvelope,
        *,
        run_id: str,
        intent: str | None = None,
    ) -> str:
        """Reserve a canonical Run directory for asynchronous execution."""
        effective_run_id, _, _ = self.run_store.create_run(
            request,
            intent or request.intent or "agent_os.pending",
            run_id=run_id,
        )
        with self._lock:
            self._prepared_run_ids.add(effective_run_id)
        root = self.run_store.load_run_paths(effective_run_id).root
        write_json(
            root / "agent_os_pending.json",
            {
                "run_id": effective_run_id,
                "request_id": request.request_id,
                "intent": intent or request.intent,
                "created_at": datetime.now(UTC).isoformat(),
            },
        )
        self._append_execution_event(
            root,
            {
                "event_type": "run_accepted",
                "run_id": effective_run_id,
                "thread_id": str(request.thread_id or f"run:{effective_run_id}"),
                "request_id": request.request_id,
                "actor": "agent_os",
                "message": "Agent OS 已接受后台运行请求。",
            },
        )
        return effective_run_id

    def adopt_prepared_run(self, run_id: str) -> None:
        """Re-register a persisted background reservation after process restart."""
        paths = self.run_store.load_run_paths(run_id)
        if read_json(paths.root / "agent_os_pending.json") is None:
            raise ValueError(
                f"run is not a persisted Agent OS background reservation: {run_id}"
            )
        with self._lock:
            self._prepared_run_ids.add(run_id)

    def _persist_response(self, response: ResponseEnvelope) -> None:
        if not response.run_id:
            return
        root = self.run_store.load_run_paths(response.run_id).root
        write_json(root / "response.json", response.model_dump(mode="json"))
