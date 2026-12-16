from __future__ import annotations

import sys
from collections.abc import Callable
from threading import RLock
from time import monotonic
from typing import Any, Literal, cast

from research_system.common.timeutil import utc_now
from research_system.runtime.core.core_loop import CoreLoopExecutor
from research_system.runtime.core.main_agent import MainAgent
from research_system.runtime.event_store import (
    record_runtime_failure,
    report_telemetry,
    telemetry_span,
)
from research_system.runtime.follow_up import FollowUpRuntime
from research_system.runtime.hooks import (
    HookRuntime,
    LifecycleInput,
)
from research_system.runtime.roles import RoleRegistry
from research_system.runtime.storage.jsonl import (
    read_json,
    write_json,
)
from research_system.runtime.storage.runs.run_store import (
    RunStore,
)
from research_system.runtime.turn_children import TurnChildren
from research_system.runtime.turn_context import TurnContext, TurnStepExecutor, TurnTask
from research_system.runtime.turn_delivery import TurnDelivery
from research_system.runtime.turn_recovery import TurnRecovery, TurnStart
from research_system.runtime.turn_regular import (
    GraphExecutor,
    GraphRunnerAdapter,
    RegularExecutor,
    RegularTask,
)
from research_system.runtime.turn_special import CompactExecutor, ReviewExecutor
from research_system.runtime.turn_tasks import CompactTask, ReviewTask, TaskFactory
from research_system.schemas.artifacts import (
    ArtifactDraft,
)
from research_system.schemas.core_runtime import (
    MainAgentRunResult,
    MainAgentState,
    RequestIntakeDecision,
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
    ResponseStatus,
)
from research_system.schemas.state_machine import (
    RUN_TERMINAL_STATUSES,
)
from research_system.schemas.turn_runtime import (
    TaskOutcome,
    TurnConfig,
    TurnExecutionMode,
    TurnSnapshot,
    TurnTaskType,
)


class TurnRunner(TurnChildren, TurnRecovery, TurnDelivery):
    """Own the root Turn lifecycle around Core and Graph execution."""

    def __init__(
        self,
        *,
        run_store: RunStore,
        main_agent: Any,
        graph_adapter: GraphRunnerAdapter,
        core_executor: TurnStepExecutor | None = None,
        hook_runtime: HookRuntime | None = None,
        timeout_seconds: float | None = None,
    ) -> None:
        self.run_store = run_store
        self.main_agent = main_agent
        self._execution_lock_guard = RLock()
        self._execution_locks: dict[str, RLock] = {}
        self._running_runs: set[str] = set()
        self.hook_runtime = hook_runtime or HookRuntime()
        self.timeout_seconds = timeout_seconds
        self.task_factory = TaskFactory()
        self.review_executor = ReviewExecutor()
        self.compact_executor = CompactExecutor()
        self.role_registry = RoleRegistry()
        self.regular_task = RegularTask(
            RegularExecutor(
                core_executor=core_executor or CoreLoopExecutor(main_agent),
                graph_executor=GraphExecutor(
                    graph_adapter,
                    child_projector=self._project_graph_children,
                ),
            )
        )

    def register_hook(
        self, event: str, callback: Callable[[Any], Any], **kwargs: Any
    ) -> None:
        """Register a process-level hook template cloned into each Turn."""
        self.hook_runtime.register(event, callback, **kwargs)

    def resolve_config(
        self,
        *,
        request: RequestEnvelope,
        decision: RequestIntakeDecision,
        execution_mode: TurnExecutionMode | None = None,
    ) -> TurnConfig:
        raw = request.constraints.get("turn_config")
        requested = None
        if isinstance(raw, TurnConfig):
            requested = raw
        elif isinstance(raw, dict):
            requested = TurnConfig.model_validate(raw)
        mode = execution_mode or (
            requested.execution_mode
            if requested is not None
            else decision.recommended_mode
        )
        config = self.task_factory.select(
            decision=decision,
            execution_mode=mode,
            requested=requested,
            request=request,
        )
        if (
            config.deadline_policy != "unbounded"
            and config.timeout_seconds is None
            and self.timeout_seconds is not None
        ):
            config = config.model_copy(update={"timeout_seconds": self.timeout_seconds})
        return config

    def execute_task(self, **kwargs: Any) -> TaskOutcome:
        """Serialize root execution per Run within and across processes."""
        run_id = str(kwargs["run_id"])
        with self._lock_for_run(run_id), self._execution_lease(run_id):
            return self._execute_task(**kwargs)

    def _execute_task(
        self,
        *,
        request: RequestEnvelope,
        decision: RequestIntakeDecision,
        run_id: str,
        thread_id: str,
        execution_mode: TurnExecutionMode,
        turn_config: TurnConfig | None = None,
        event_callback: Callable[[dict[str, Any]], None] | None = None,
        resume: bool = False,
        recover: bool = False,
        graph: Any | None = None,
        seed_artifacts: list[ArtifactDraft] | None = None,
        rerun_from: str | None = None,
    ) -> TaskOutcome:
        run_root = self.run_store.load_run_paths(run_id).root
        persisted_turn = self._read_persisted_turn(run_root)
        # A persisted Turn is the source of truth during recovery. Resolving
        # current defaults first would make a config-file change look like a
        # mutation of an already-running Turn.
        config = (
            persisted_turn.config
            if persisted_turn is not None
            else turn_config
            or self.resolve_config(
                request=request,
                decision=decision,
                execution_mode=execution_mode,
            )
        )
        is_graph_rerun = execution_mode == "graph" and bool(rerun_from)
        start = self._prepare_turn(
            request, run_id, thread_id, config, recover, resume, is_graph_rerun
        )
        context = TurnContext(
            request=request,
            decision=decision,
            run_id=run_id,
            thread_id=thread_id,
            turn=start.turn,
            config=start.turn.config,
            run_store=self.run_store,
            main_agent=self.main_agent,
            event_callback=None,
            resume=start.resume,
            graph=graph,
            seed_artifacts=list(seed_artifacts) if seed_artifacts is not None else [],
            rerun_from=rerun_from,
            recovery_continuation=start.recovery_continuation,
            worker_restart_recovery=start.recovered_running,
        )
        active_task_type = self._bind_execution(context, event_callback)
        self._begin_turn(context, start, execution_mode, is_graph_rerun)
        return self._run_task(context, start, execution_mode, active_task_type)

    def _bind_execution(
        self,
        context: TurnContext,
        event_callback: Callable[[dict[str, object]], None] | None,
    ) -> TurnTaskType:
        turn = context.turn
        config = context.config
        context.event_callback = self._event_observer(context, event_callback)
        context.followup_task_handler = lambda request: self._followup_task_internal(
            context.run_id,
            request,
        )
        context.deadline_at = self._monotonic_deadline(turn.deadline_at)

        def emit(event_type: str, payload: dict[str, object]) -> None:
            self._emit(
                context,
                event_type,
                task_type=config.task_type,
                execution_mode=config.execution_mode,
                **{
                    key: value
                    for key, value in payload.items()
                    if key not in {"run_id", "thread_id", "turn_id"}
                },
            )

        context.hook_runtime = self.hook_runtime.clone(
            policy=(config.hook_config.policy if config.hook_config else None),
            emitter=emit,
        )
        context.follow_up_runtime = FollowUpRuntime(
            root=context.root,
            run_id=context.run_id,
            turn_id=turn.turn_id,
            config=config.follow_up_config,
            emitter=emit,
        )
        self._prepare_resume_control(context)
        persisted_task = context.follow_up_runtime.state
        continuation = persisted_task.continuation if context.resume else None
        if (
            continuation
            and str(continuation.get("source") or "") == "compact"
            and persisted_task.task_type == "regular"
        ):
            active_task_type: TurnTaskType = "regular"
            context.follow_up_runtime.state = persisted_task.model_copy(
                update={"execution_mode": config.execution_mode}
            )
            context.follow_up_runtime.persist()
            self._emit(
                context,
                "compact_continuation_resumed",
                task_type=active_task_type,
                execution_mode=config.execution_mode,
            )
        else:
            active_task_type = (
                "review"
                if continuation
                and str(continuation.get("resume_task_type") or "") == "review"
                else config.task_type
            )
            context.follow_up_runtime.bind_execution(
                task_type=active_task_type,
                execution_mode=config.execution_mode,
            )
        return active_task_type

    def _begin_turn(
        self,
        context: TurnContext,
        start: TurnStart,
        execution_mode: TurnExecutionMode,
        is_graph_rerun: bool,
    ) -> None:
        config = context.config
        if start.created:
            self._emit(context, "turn_received", task_type=config.task_type)
            self._emit(
                context,
                "turn_ready",
                task_type=config.task_type,
                execution_mode=config.execution_mode,
                reason_codes=list(config.selection.reason_codes),
            )
        if start.recovered_running:
            self._emit(
                context,
                "turn_recovered_after_worker_restart",
                task_type=config.task_type,
            )
        if start.resume and not start.recovered_running:
            self._emit(
                context,
                "turn_resumed",
                task_type=config.task_type,
                execution_mode=config.execution_mode,
            )
        if is_graph_rerun and context.turn.status in RUN_TERMINAL_STATUSES:
            # Partial rerun is an explicit Graph operation. Preserve the
            # original terminal checkpoint, then reopen this same Turn through
            # the state machine before GraphRunner resumes from the node.
            self._set_status(context, "paused")
        elif context.turn.status in {"gated", "completed_partial"}:
            self._set_status(context, "paused")
        if context.turn.status not in {"paused", "waiting_approval"}:
            self._set_status(context, "ready")
        self._emit(
            context,
            "task_selected",
            task_type=config.task_type,
            execution_mode=execution_mode,
            reason_codes=list(config.selection.reason_codes),
        )
        self._set_status(context, "running")
        self._emit(
            context,
            "turn_started",
            task_type=config.task_type,
            execution_mode=execution_mode,
        )
        _start_hook(context, start.turn, "TurnStart")

    def _run_task(
        self,
        context: TurnContext,
        start: TurnStart,
        execution_mode: TurnExecutionMode,
        active_task_type: TurnTaskType,
    ) -> TaskOutcome:
        run_id = context.run_id
        config = context.config
        resume = start.resume
        self._running_runs.add(run_id)
        finished = False
        try:
            if start.created:
                _start_hook(context, start.turn, "SessionStart")
            outcome = None if resume else self._submit_prompt(context)
            if outcome is None:
                task = self.task_factory.build(
                    config,
                    self.regular_task,
                    review_executor=self.review_executor,
                    compact_executor=self.compact_executor,
                    active_task_type=active_task_type,
                )
                outcome = task.resume(context) if resume else task.start(context)
            outcome = self._complete_task(context, outcome, execution_mode)
            finished = True
            return outcome
        finally:
            try:
                # Leave cancellation and process exits to their owner.
                if not finished and isinstance(exc := sys.exception(), Exception):
                    self._record_turn_failure(context, exc)
            finally:
                self._running_runs.discard(run_id)

    def _submit_prompt(self, context: TurnContext) -> TaskOutcome | None:
        run_id = context.run_id
        request = context.request
        thread_id = context.thread_id
        config = context.config
        turn = context.turn
        allowed, rewritten = cast(HookRuntime, context.hook_runtime).run_event(
            "UserPromptSubmit",
            {
                "run_id": run_id,
                "thread_id": thread_id,
                "request_id": request.request_id,
                "turn_id": turn.turn_id,
                "user_query": context.request.user_query,
                "request": context.request.model_dump(mode="json"),
            },
        )
        if allowed:
            if config.hook_config and config.hook_config.policy.allow_input_rewrite:
                rewritten_query = str(rewritten.get("user_query") or "").strip()
                if rewritten_query and rewritten_query != context.request.user_query:
                    context.request = context.request.model_copy(
                        update={"user_query": rewritten_query}
                    )
                    self._emit(
                        context,
                        "user_prompt_rewritten",
                        source="hook",
                        operation_id=f"user-prompt-rewrite:{run_id}",
                    )
        else:
            reason = str(
                rewritten.get("_hook_block_reason")
                or "UserPromptSubmit hook blocked the request."
            )
            return self._input_hook_blocked_outcome(context, reason)
        return None

    def _complete_task(
        self,
        context: TurnContext,
        outcome: TaskOutcome,
        execution_mode: TurnExecutionMode,
    ) -> TaskOutcome:
        run_id = context.run_id
        thread_id = context.thread_id
        config = context.config
        if context.deadline_at is not None and monotonic() >= context.deadline_at:
            if outcome.status not in RUN_TERMINAL_STATUSES:
                outcome = outcome.model_copy(
                    update={
                        "status": "timed_out",
                        "error": "Turn 超过了配置的超时时间。",
                    }
                )
            else:
                self._emit(
                    context,
                    "turn_deadline_exceeded_after_terminal",
                    terminal_status=outcome.status,
                )
        self._finish_turn(context, outcome)
        if outcome.status in {"cancelled", "timed_out"}:
            cast(HookRuntime, context.hook_runtime).run_lifecycle(
                LifecycleInput(
                    event="TurnAbort",
                    run_id=run_id,
                    thread_id=thread_id,
                    turn_id=context.turn.turn_id,
                    task_type=config.task_type,
                    status=outcome.status,
                    reason=outcome.error,
                )
            )
        else:
            cast(HookRuntime, context.hook_runtime).run_lifecycle(
                LifecycleInput(
                    event="TurnStop",
                    run_id=run_id,
                    thread_id=thread_id,
                    turn_id=context.turn.turn_id,
                    task_type=config.task_type,
                    status=outcome.status,
                )
            )
        self._sync_event_cursor(context)
        self._emit(
            context,
            self._completion_event(outcome.status),
            status=outcome.status,
            task_type=config.task_type,
            execution_mode=execution_mode,
        )
        return outcome

    def _record_turn_failure(self, context: TurnContext, exc: Exception) -> None:
        record_runtime_failure("turn.execute", exc)
        error = f"{exc.__class__.__name__}: {exc}"
        # A post-completion observer, lifecycle hook, or response-side
        # persistence failure must not replace the original exception with
        # an illegal terminal -> failed transition.  Preserve the durable
        # terminal result (and its committed artifacts) while recording
        # the post-processing error for diagnostics.
        failure_status = (
            context.turn.status
            if context.turn.status in RUN_TERMINAL_STATUSES
            else self._transition_status(context.turn.status, "failed")
        )
        context.turn = context.turn.model_copy(
            update={
                "status": failure_status,
                "error": error,
            }
        )
        self._persist_turn(context.turn)
        cast(HookRuntime, context.hook_runtime).run_lifecycle(
            LifecycleInput(
                event="TurnError",
                run_id=context.run_id,
                thread_id=context.thread_id,
                turn_id=context.turn.turn_id,
                task_type=context.config.task_type,
                status="failed",
                reason=error,
            )
        )
        self._emit(
            context,
            "turn_failed",
            error=error,
        )

    def run(
        self,
        *,
        request: RequestEnvelope,
        decision: RequestIntakeDecision,
        run_id: str,
        thread_id: str,
        execution_mode: TurnExecutionMode,
        turn_config: TurnConfig | None = None,
        response_factory: Callable[[Any], ResponseEnvelope],
        event_callback: Callable[[dict[str, Any]], None] | None = None,
        resume: bool = False,
        recover: bool = False,
    ) -> ResponseEnvelope:
        if not resume:
            persisted = read_json(
                self.run_store.load_run_paths(run_id).root / "response.json"
            )
            if isinstance(persisted, dict):
                persisted_response = ResponseEnvelope.model_validate(persisted)
                # An intake clarification is an intermediate response. A
                # follow-up on the same run must continue into the Turn.
                if persisted_response.status != "needs_clarification":
                    return persisted_response
        is_report = bool(request.slots.get("report_data_manifest")) or any(
            request.constraints.get(key)
            for key in (
                "formal_report",
                "report_requires_bundle",
                "canonical_uzi_analysis",
                "fund_holding_report_child",
            )
        )
        observation = (
            report_telemetry(run_id=run_id, request=request, resume=resume)
            if is_report
            else telemetry_span("run.execute", run_id=run_id, operation="run")
        )
        with observation as telemetry:
            outcome = self.execute_task(
                request=request,
                decision=decision,
                run_id=run_id,
                thread_id=thread_id,
                execution_mode=execution_mode,
                turn_config=turn_config,
                event_callback=event_callback,
                resume=resume,
                recover=recover,
            )
            response = self.finalize(outcome=outcome, response_factory=response_factory)
            telemetry["outcome"] = response.status
            return response

    def resume(
        self,
        run_id: str,
        *,
        request: RequestEnvelope | None = None,
        decision: RequestIntakeDecision | None = None,
        response_factory: Callable[[Any], ResponseEnvelope] | None = None,
        event_callback: Callable[[dict[str, Any]], None] | None = None,
    ) -> ResponseEnvelope:
        """Resume a persisted Turn without creating a new root Run."""
        root = self.run_store.load_run_paths(run_id).root
        request = request or RequestEnvelope.model_validate(
            read_json(root / "request.json") or {}
        )
        turn = TurnSnapshot.model_validate(read_json(root / "turn_state.json") or {})
        request_payload = read_json(root / "agent_os_request.json") or {}
        decision_payload = (
            request_payload.get("request_intake")
            if isinstance(request_payload, dict)
            else None
        )
        decision = decision or (
            RequestIntakeDecision.model_validate(decision_payload)
            if isinstance(decision_payload, dict)
            else RequestIntakeDecision(
                status="accepted",
                request_kind="domain_task"
                if turn.execution_mode == "graph"
                else "conversation",
                recommended_mode=turn.execution_mode,
                intent=request.intent,
            )
        )
        if response_factory is None:

            def response_factory(result: Any) -> ResponseEnvelope:
                return _resume_response(result, request, turn, run_id)

        return self.run(
            request=request,
            decision=decision,
            run_id=run_id,
            thread_id=turn.thread_id,
            execution_mode=turn.execution_mode,
            turn_config=turn.config,
            response_factory=response_factory,
            event_callback=event_callback,
            resume=True,
            recover=True,
        )

    def _input_hook_blocked_outcome(
        self, context: TurnContext, reason: str
    ) -> TaskOutcome:
        continuation = {
            "source": "user_prompt_submit_hook",
            "operation_id": f"user-prompt-submit:{context.run_id}",
            "reason": reason,
        }
        if context.follow_up_runtime is not None:
            context.follow_up_runtime.state = (
                context.follow_up_runtime.state.model_copy(
                    update={"continuation": continuation}
                )
            )
            context.follow_up_runtime.persist()
        self._emit(context, "user_prompt_submit_blocked", reason=reason)

        if context.config.execution_mode == "graph":
            graph = context.graph or ExecutionGraph(
                domain_id=context.decision.domain_id or "unknown",
                objective=context.request.user_query,
            )
            result: Any = ExecutionRunResult(
                snapshot=ExecutionRunSnapshot(
                    run_id=context.run_id,
                    thread_id=context.thread_id,
                    request_id=context.request.request_id,
                    graph=graph,
                    status="gated",
                )
            )
            write_json(
                context.root / "execution_snapshot.json",
                result.snapshot.model_dump(mode="json"),
            )
        else:
            state = self._persist_blocked_state(context, reason, continuation)
            result = MainAgentRunResult(
                run_id=context.run_id,
                thread_id=context.thread_id,
                request_id=context.request.request_id,
                status="gated",
                mode=context.config.execution_mode,
                intent=context.decision.intent,
                message=reason,
                continuation=continuation,
                state=state,
            )
        return TaskOutcome(
            execution_mode=context.config.execution_mode,
            status="gated",
            result=result,
            continuation=continuation,
            reason_codes=["user_prompt_submit_blocked"],
            error=reason,
        )

    def _persist_blocked_state(
        self, context: TurnContext, reason: str, continuation: dict[str, str]
    ) -> MainAgentState:
        state_payload = read_json(context.root / "main_agent_state.json")
        state = (
            MainAgentState.model_validate(state_payload)
            if isinstance(state_payload, dict)
            else MainAgentState(
                run_id=context.run_id,
                thread_id=context.thread_id,
                request_id=context.request.request_id,
                mode=context.config.execution_mode,
                intent=context.decision.intent,
            )
        )
        state = state.model_copy(
            update={
                "status": "gated",
                "error": reason,
                "continuation": continuation,
                "updated_at": utc_now(),
            }
        )
        if isinstance(self.main_agent, MainAgent):
            self.main_agent._persist_state(context.root, state)
        else:
            # An external agent can supply its own persistence method.
            persist_state = getattr(self.main_agent, "_persist_state", None)
            if callable(persist_state):
                persist_state(context.root, state)
            else:
                write_json(
                    context.root / "main_agent_state.json",
                    state.model_dump(mode="json"),
                )
        return state


def _resume_response(
    result: object, request: RequestEnvelope, turn: TurnSnapshot, run_id: str
) -> ResponseEnvelope:
    if isinstance(result, MainAgentRunResult):
        status: str = result.status
        message = result.message or f"Turn 状态：{status}"
        progress_status: str | None = status
    elif type(result) is ExecutionRunResult:
        # The original graph envelope has no top-level status or message.
        status = "completed"
        message = "Turn 状态：completed"
        progress_status = None
    else:
        # An external executor may expose a sparse result object.
        status = getattr(result, "status", "completed")
        message = str(
            getattr(result, "message", None)
            or f"Turn 状态：{getattr(result, 'status', 'completed')}"
        )
        progress_status = getattr(result, "status", "")
    return ResponseEnvelope(
        request_id=request.request_id,
        run_id=run_id,
        thread_id=turn.thread_id,
        mode=turn.execution_mode,
        task_type=turn.task_type,
        status=cast(ResponseStatus, status),
        message=message,
        progress=ProgressState(
            current_phase="turn",
            active_agent="main_agent",
            latest_event="turn_resumed",
            status_message="Turn 已恢复",
            percent=100
            if progress_status in {"completed", "failed", "cancelled", "gated"}
            else 0,
        ),
    )


def _start_hook(
    context: TurnContext,
    turn: TurnSnapshot,
    event: Literal["TurnStart", "SessionStart"],
) -> None:
    cast(HookRuntime, context.hook_runtime).run_lifecycle(
        LifecycleInput(
            event=event,
            run_id=context.run_id,
            thread_id=context.thread_id,
            turn_id=turn.turn_id,
            task_type=context.config.task_type,
            status="running",
        )
    )


__all__ = [
    "CoreLoopExecutor",
    "GraphExecutor",
    "GraphRunnerAdapter",
    "RegularExecutor",
    "RegularTask",
    "ReviewTask",
    "CompactTask",
    "TaskFactory",
    "TurnTask",
    "TurnContext",
    "TurnRunner",
]
