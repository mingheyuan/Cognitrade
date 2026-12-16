"""Replay, resume and recover saved core and graph executions."""

from __future__ import annotations

from abc import ABC, abstractmethod
from collections.abc import Callable, Mapping
from typing import cast

from research_system.runtime.agent_delivery import RunDelivery
from research_system.runtime.agent_requests import (
    EventCallback,
    parse_run_document,
    read_run_fields,
)
from research_system.runtime.execution.core.graph_runner import ExecutionGraphRunner
from research_system.runtime.storage.jsonl import read_json, write_json
from research_system.runtime.turn_runner import TurnRunner
from research_system.schemas.artifacts import ArtifactDraft
from research_system.schemas.core_runtime import (
    MainAgentRunResult,
    MainAgentState,
    RequestIntakeDecision,
)
from research_system.schemas.execution_graph import ExecutionGraph
from research_system.schemas.execution_runtime import (
    ExecutionRunResult,
    ExecutionRunSnapshot,
    GraphStepOutcome,
)
from research_system.schemas.protocol import (
    RequestEnvelope,
    ResponseEnvelope,
)
from research_system.schemas.state_machine import RUN_TERMINAL_STATUSES
from research_system.schemas.turn_runtime import TurnConfig


def _parse_turn_config(turn: object) -> TurnConfig | None:
    config = turn.get("config") if isinstance(turn, dict) else None
    return TurnConfig.model_validate(config) if isinstance(config, dict) else None


def _parse_turn_status(turn: Mapping[str, object] | None) -> str:
    return str(turn.get("status") or "") if turn else ""


class RunRecovery(RunDelivery, ABC):
    turn_runner: TurnRunner
    _continuation_preflight: Callable[[RequestEnvelope], None] | None

    @abstractmethod
    def _runner(
        self,
        run_id: str,
        *,
        event_callback: EventCallback | None = None,
        turn_id: str | None = None,
        deadline_at: float | None = None,
    ) -> ExecutionGraphRunner: ...

    @abstractmethod
    def _run_graph_runner(
        self,
        *,
        run_id: str,
        request: RequestEnvelope,
        thread_id: str,
        graph: ExecutionGraph | None = None,
        seed_artifacts: list[ArtifactDraft] | None = None,
        event_callback: EventCallback | None = None,
        turn_id: str | None = None,
        resume: bool = False,
        intent: str | None = None,
        step: bool = False,
        deadline_at: float | None = None,
    ) -> GraphStepOutcome | ExecutionRunResult: ...

    def _validate_continuation_request(self, request: RequestEnvelope) -> None:
        callback = self._continuation_preflight
        if callable(callback):
            callback(request)

    def replay(self, run_id: str) -> ExecutionRunSnapshot:
        return self._runner(run_id).replay()

    def resume(self, run_id: str) -> ExecutionRunResult:
        detail = self.inspect_run(run_id, include_artifacts=False)
        if detail.get("mode") == "core":
            state = MainAgentState.model_validate(detail["snapshot"])
            turn_status = _parse_turn_status(detail.get("turn"))
            recover = turn_status in {"timed_out", "failed", "cancelled"}
            if (
                state.status != "paused"
                and turn_status
                not in {"running", "paused", "waiting_approval", "gated"}
                and not recover
            ):
                raise ValueError(f"core run is not resumable: {state.status}")
            request, decision = self._load_core_request(run_id)
            self._validate_continuation_request(request)
            core_result, _ = self._resume_core_task(
                request=request,
                decision=decision,
                state=state,
                recover=recover,
            )
            return core_result  # type: ignore[return-value]
        request, decision = self._load_graph_request(run_id)
        self._validate_continuation_request(request)
        snapshot = detail["snapshot"]
        turn_config = self._stored_turn_config(detail)
        turn_status = _parse_turn_status(detail.get("turn"))
        outcome = self.turn_runner.execute_task(
            request=request,
            decision=decision,
            run_id=run_id,
            thread_id=str(snapshot.get("thread_id") or f"thread_{run_id}"),
            execution_mode="graph",
            turn_config=turn_config,
            resume=True,
            recover=turn_status in {"timed_out", "failed", "cancelled"},
        )
        result = cast(ExecutionRunResult, outcome.result)
        self._update_graph_agent_state(result)
        self._write_summary(result)
        self.turn_runner.finalize(
            outcome=outcome,
            response_factory=lambda value: self._response_from_graph(request, value),
        )
        return result

    def rerun_from(self, run_id: str, node_id: str) -> ExecutionRunResult:
        detail = self.inspect_run(run_id, include_artifacts=False)
        if detail.get("mode") == "core":
            raise ValueError(
                "Core Agent Loop runs do not expose graph nodes for partial rerun"
            )
        request, decision = self._load_graph_request(run_id)
        self._validate_continuation_request(request)
        snapshot = detail["snapshot"]
        turn_config = self._stored_turn_config(detail)
        outcome = self.turn_runner.execute_task(
            request=request,
            decision=decision,
            run_id=run_id,
            thread_id=str(snapshot.get("thread_id") or f"thread_{run_id}"),
            execution_mode="graph",
            turn_config=turn_config,
            resume=True,
            rerun_from=node_id,
        )
        result = cast(ExecutionRunResult, outcome.result)
        self.turn_runner.finalize(
            outcome=outcome,
            response_factory=lambda value: self._response_from_graph(request, value),
        )
        return result

    def pause(self, run_id: str) -> bool:
        paths = self.run_store.load_run_paths(run_id)
        turn_payload = read_json(paths.turn_state)
        if not isinstance(turn_payload, dict):
            control = read_run_fields(paths.root / "execution_control.json")
            cancel_requested = bool(control.get("cancel_requested"))
            write_json(
                paths.root / "execution_control.json",
                {
                    **control,
                    "pause_requested": not cancel_requested,
                    "cancel_requested": cancel_requested,
                },
            )
            return True
        status = str(turn_payload.get("status") or "")
        if status in RUN_TERMINAL_STATUSES or status in {"paused", "waiting_approval"}:
            return False
        self.turn_runner.pause(run_id, reason="调用方已请求暂停运行。")
        return True

    def cancel(self, run_id: str) -> bool:
        paths = self.run_store.load_run_paths(run_id)
        turn_payload = read_json(paths.turn_state)
        if not isinstance(turn_payload, dict):
            control = read_run_fields(paths.root / "execution_control.json")
            write_json(
                paths.root / "execution_control.json",
                {**control, "pause_requested": False, "cancel_requested": True},
            )
            return True
        status = str(turn_payload.get("status") or "")
        if status in RUN_TERMINAL_STATUSES or status == "cancelled":
            return False
        self.turn_runner.cancel(run_id, reason="调用方已请求取消运行。")
        return True

    def _load_core_request(
        self, run_id: str
    ) -> tuple[RequestEnvelope, RequestIntakeDecision]:
        root = self.run_store.load_run_paths(run_id).root
        payload = parse_run_document(
            read_json(root / "agent_os_request.json"), "core run request", run_id
        )
        request_payload = parse_run_document(
            payload.get("request"), "core run request", run_id
        )
        decision_payload = parse_run_document(
            payload.get("request_intake"), "core run intake decision", run_id
        )
        return (
            RequestEnvelope.model_validate(request_payload),
            RequestIntakeDecision.model_validate(decision_payload),
        )

    def _resume_core_task(
        self,
        *,
        request: RequestEnvelope,
        decision: RequestIntakeDecision,
        state: MainAgentState,
        recover: bool = False,
    ) -> tuple[MainAgentRunResult, ResponseEnvelope]:
        turn_payload = read_json(
            self.run_store.load_run_paths(state.run_id).root / "turn_state.json"
        )
        turn_config = _parse_turn_config(turn_payload)
        outcome = self.turn_runner.execute_task(
            request=request,
            decision=decision,
            run_id=state.run_id,
            thread_id=state.thread_id,
            execution_mode=state.mode,
            turn_config=turn_config,
            resume=True,
            recover=recover,
        )
        result = outcome.result
        self._write_core_summary(result)
        response = self.turn_runner.finalize(
            outcome=outcome,
            response_factory=lambda value: self._response_from_core(request, value),
        )
        return result, response

    @staticmethod
    def _stored_turn_config(detail: Mapping[str, object]) -> TurnConfig | None:
        payload = detail.get("turn")
        return _parse_turn_config(payload)

    def _load_graph_request(
        self, run_id: str
    ) -> tuple[RequestEnvelope, RequestIntakeDecision]:
        root = self.run_store.load_run_paths(run_id).root
        payload = parse_run_document(
            read_json(root / "agent_os_request.json"), "graph run request", run_id
        )
        request_payload = parse_run_document(
            payload.get("request"), "graph run request envelope", run_id
        )
        request = RequestEnvelope.model_validate(request_payload)
        decision = RequestIntakeDecision(
            status="accepted",
            request_kind="domain_task",
            recommended_mode="graph",
            intent=str(payload.get("intent") or request.intent or "") or None,
            domain_id=str(payload.get("domain_id") or "") or None,
            confidence=1.0,
        )
        return request, decision

    def _resume_graph_task(
        self,
        run_id: str,
        *,
        thread_id: str | None = None,
        event_callback: EventCallback | None = None,
        step: bool = False,
        deadline_at: float | None = None,
    ) -> GraphStepOutcome | ExecutionRunResult:
        turn_payload = read_json(
            self.run_store.load_run_paths(run_id).root / "turn_state.json"
        )
        request, _ = self._load_graph_request(run_id)
        return self._run_graph_runner(
            run_id=run_id,
            request=request,
            thread_id=str(thread_id or request.thread_id or f"thread_{run_id}"),
            event_callback=event_callback,
            turn_id=(
                str(turn_payload.get("turn_id"))
                if isinstance(turn_payload, dict) and turn_payload.get("turn_id")
                else None
            ),
            resume=True,
            deadline_at=deadline_at,
            step=step,
        )

    def _recover_graph_task(
        self,
        run_id: str,
        *,
        thread_id: str | None = None,
        event_callback: EventCallback | None = None,
        step: bool = False,
        deadline_at: float | None = None,
    ) -> GraphStepOutcome | ExecutionRunResult:
        """Prepare a terminal Graph checkpoint for a Turn recovery continuation."""
        if not step:
            raise ValueError("Graph recovery must be advanced through TurnRunner")
        return self._prepare_graph_recovery(
            run_id,
            thread_id,
            event_callback,
            deadline_at,
            lambda runner: runner.recover_terminal(),
        )

    def _recover_graph_worker_task(
        self,
        run_id: str,
        *,
        thread_id: str | None = None,
        event_callback: EventCallback | None = None,
        step: bool = False,
        deadline_at: float | None = None,
    ) -> GraphStepOutcome | ExecutionRunResult:
        """Requeue in-flight Graph nodes before the next Turn safe point."""
        if not step:
            raise ValueError(
                "Graph worker recovery must be advanced through TurnRunner"
            )
        return self._prepare_graph_recovery(
            run_id,
            thread_id,
            event_callback,
            deadline_at,
            lambda runner: runner.recover_worker_restart(),
        )

    def _prepare_graph_recovery(
        self,
        run_id: str,
        thread_id: str | None,
        event_callback: EventCallback | None,
        deadline_at: float | None,
        recover: Callable[[ExecutionGraphRunner], object],
    ) -> GraphStepOutcome | ExecutionRunResult:
        request, _ = self._load_graph_request(run_id)
        self._validate_continuation_request(request)
        runner = self._runner(
            run_id,
            event_callback=event_callback,
            turn_id=str(
                read_run_fields(
                    self.run_store.load_run_paths(run_id).root / "turn_state.json"
                ).get("turn_id")
            )
            or None,
            deadline_at=deadline_at,
        )
        recover(runner)
        return self._resume_graph_task(
            run_id,
            thread_id=str(thread_id or request.thread_id or f"thread_{run_id}"),
            event_callback=event_callback,
            deadline_at=deadline_at,
            step=True,
        )

    def _rerun_graph_task(
        self,
        run_id: str,
        node_id: str,
        *,
        thread_id: str | None = None,
        event_callback: EventCallback | None = None,
        step: bool = False,
        deadline_at: float | None = None,
    ) -> GraphStepOutcome | ExecutionRunResult:
        request, _ = self._load_graph_request(run_id)
        self._validate_continuation_request(request)
        turn_payload = read_json(
            self.run_store.load_run_paths(run_id).root / "turn_state.json"
        )
        runner = self._runner(
            run_id,
            event_callback=event_callback,
            turn_id=(
                str(turn_payload.get("turn_id"))
                if isinstance(turn_payload, dict) and turn_payload.get("turn_id")
                else None
            ),
            deadline_at=deadline_at,
        )
        runner.rerun_from(node_id)
        return self._run_graph_runner(
            run_id=run_id,
            request=request,
            thread_id=str(thread_id or request.thread_id or f"thread_{run_id}"),
            event_callback=event_callback,
            turn_id=(
                str(turn_payload.get("turn_id"))
                if isinstance(turn_payload, dict) and turn_payload.get("turn_id")
                else None
            ),
            resume=True,
            deadline_at=deadline_at,
            step=step,
        )
