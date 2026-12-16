from __future__ import annotations

from collections.abc import Callable, Iterable
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal, cast

from research_system.common.timeutil import utc_now
from research_system.runtime.core.approvals import HumanApprovalStore
from research_system.runtime.core.core_loop import CoreLoopExecutor
from research_system.runtime.core.id_utils import generate_ulid
from research_system.runtime.core.main_agent import MainAgent
from research_system.runtime.core.tool_registry import (
    CoreToolContext,
    build_core_tool_registry,
)
from research_system.runtime.follow_up import FollowUpRuntime
from research_system.runtime.hooks import (
    HookRuntime,
)
from research_system.runtime.roles import ChildTurnRuntime, RoleRegistry
from research_system.runtime.storage.jsonl import (
    read_json,
    write_json,
)
from research_system.runtime.storage.runs.run_store import (
    compact_persisted_request,
)
from research_system.runtime.turn_artifacts import (
    normalize_root_artifact_scope,
    project_child_artifacts,
)
from research_system.runtime.turn_context import TurnContext
from research_system.runtime.turn_control import (
    TurnControl,
    isolate_turn_task,
    read_turn,
)
from research_system.schemas.core_runtime import (
    RequestIntakeDecision,
)
from research_system.schemas.execution_runtime import (
    ExecutionRunResult,
)
from research_system.schemas.protocol import (
    RequestEnvelope,
)
from research_system.schemas.subagents import RoleContract
from research_system.schemas.turn_runtime import (
    ChildTurnSnapshot,
    FollowUpConfig,
    FollowupTaskRequest,
    FollowupTaskResult,
    HookConfig,
    TaskOutcome,
    TaskSelection,
    TurnConfig,
    TurnSnapshot,
)


class TurnChildren(TurnControl):
    main_agent: Any
    role_registry: RoleRegistry
    hook_runtime: HookRuntime

    def _project_graph_children(
        self,
        context: TurnContext,
        result: ExecutionRunResult,
    ) -> list[str]:
        runtime = ChildTurnRuntime(context.root)
        children: Iterable[ChildTurnSnapshot] = runtime.project_graph(
            parent_turn_id=context.turn.turn_id,
            parent_run_id=context.run_id,
            snapshot=result.snapshot,
        )
        for child in children:
            if not any(
                item.role_id == child.role_id for item in self.role_registry.list()
            ):
                self.role_registry.register(
                    RoleContract.model_validate(
                        child.role_contract
                        or {
                            "role_id": child.role_id,
                            "role_version": "graph",
                            "display_name": child.role_id,
                            "objective": child.objective or child.role_id,
                            "source": "pack",
                        }
                    )
                )
            project_child_artifacts(
                parent_root=context.root,
                parent_turn=context.turn,
                child=child,
                artifact_ids=list(child.artifact_ids),
                parent_request=context.request,
            )
        normalize_root_artifact_scope(
            parent_root=context.root,
            parent_turn=context.turn,
            parent_request=context.request,
            artifact_ids=[*list(result.artifact_ids), *list(result.final_artifact_ids)],
        )
        context.turn = context.turn.model_copy(
            update={"child_turns": children, "updated_at": utc_now()}
        )
        self._persist_turn(context.turn)
        self._emit(
            context,
            "child_turns_projected",
            child_turn_ids=[item.child_turn_id for item in children],
            node_ids=[item.parent_node_id for item in children if item.parent_node_id],
        )
        return [item.child_turn_id for item in children]

    def followup_task(
        self,
        run_id: str,
        request: FollowupTaskRequest,
    ) -> FollowupTaskResult:
        """Submit a ChildTurn follow-up through the governed Core Tool path."""
        with self._lock_for_run(run_id), self._execution_lease(run_id):
            root = self.run_store.load_run_paths(run_id).root
            turn = read_turn(root, run_id)
            existing_operation = any(
                item.operation_id == request.operation_id
                for item in FollowUpRuntime(
                    root=root,
                    run_id=run_id,
                    turn_id=turn.turn_id,
                    config=turn.config.follow_up_config,
                ).state.pending_inputs
            )
            if isinstance(self.main_agent, MainAgent):
                registry: Any = self.main_agent.tools
            else:
                # An injected agent can use the built-in registry for follow-up only.
                registry = getattr(self.main_agent, "tools", None)
                if registry is None or not callable(getattr(registry, "invoke", None)):
                    registry = build_core_tool_registry()
            tool_result = registry.invoke(
                tool_name="core.followup.task",
                arguments=request.model_dump(mode="json"),
                context=CoreToolContext(
                    run_id=run_id,
                    thread_id=turn.thread_id,
                    request_id=turn.request_id,
                    turn_id=turn.turn_id,
                    run_root=root,
                    actor="system",
                    allowed_tools=frozenset({"core.followup.task"}),
                    allowed_permissions=frozenset({"turn:followup"}),
                    followup_task_handler=lambda item: self._followup_task_internal(
                        run_id, item
                    ),
                    idempotency_key=(
                        f"{run_id}:followup:{request.operation_id}:{generate_ulid()}"
                    ),
                ),
            )
            if tool_result.status != "completed" or not isinstance(
                tool_result.output, dict
            ):
                return FollowupTaskResult(
                    target_child_turn_id=request.target_child_turn_id,
                    accepted=False,
                    delivery="rejected",
                    reason=tool_result.error or "follow-up Tool 调用已被拒绝",
                )
            result = FollowupTaskResult.model_validate(tool_result.output)
            if existing_operation and not result.duplicate:
                result = result.model_copy(update={"duplicate": True})
            return result

    def _followup_task_internal(
        self,
        run_id: str,
        request: FollowupTaskRequest,
    ) -> FollowupTaskResult:
        """Run Follow-up logic while the enclosing Turn already owns its lease."""
        root = self.run_store.load_run_paths(run_id).root
        turn = read_turn(root, run_id)
        rejection = _followup_rejection(turn, request)
        if rejection is not None:
            return rejection
        event_turn = turn

        def emit_followup(event_type: str, event_payload: dict[str, Any]) -> None:
            nonlocal event_turn
            event_turn = self._append_snapshot_event(
                event_turn,
                event_type,
                **{
                    key: value
                    for key, value in event_payload.items()
                    if key not in {"run_id", "thread_id", "turn_id"}
                },
            )

        runtime = FollowUpRuntime(
            root=root,
            run_id=run_id,
            turn_id=turn.turn_id,
            config=turn.config.follow_up_config,
            emitter=emit_followup,
        )
        emit_followup(
            "followup_task_started",
            {
                "target_child_turn_id": request.target_child_turn_id,
                "target_agent_id": request.target_agent_id,
                "operation_id": request.operation_id,
            },
        )
        result = runtime.followup_task(
            request,
            known_child_turn_ids={item.child_turn_id for item in turn.child_turns},
        )
        if (
            result.accepted
            and result.delivery == "triggered_new_turn"
            and not result.duplicate
        ):
            event_turn, result, queued = self._queue_continuation(
                root, event_turn, request, runtime, result
            )
            if queued is not None:
                emit_followup(
                    "child_turn_queued",
                    {
                        "target_child_turn_id": queued.child_turn_id,
                        "parent_node_id": queued.parent_node_id,
                        "relation": queued.relation,
                        "operation_id": request.operation_id,
                    },
                )
            if result.target_turn_id and self._child_execution_available():
                event_turn = self._execute_child_followup(
                    parent_turn=event_turn,
                    child_turn_id=result.target_turn_id,
                    message=request.message,
                )
        runtime.record_operation_result(request.operation_id, result)
        _emit_result(emit_followup, result)
        return result

    def _queue_continuation(
        self,
        root: Path,
        turn: TurnSnapshot,
        request: FollowupTaskRequest,
        runtime: FollowUpRuntime,
        result: FollowupTaskResult,
    ) -> tuple[TurnSnapshot, FollowupTaskResult, ChildTurnSnapshot | None]:
        target_child = next(
            item
            for item in turn.child_turns
            if item.child_turn_id == request.target_child_turn_id
        )
        if target_child.status in {
            "ready",
            "completed",
            "completed_partial",
            "gated",
            "failed",
            "cancelled",
            "timed_out",
            "paused",
            "waiting_approval",
        }:
            continuation = ChildTurnRuntime(root).spawn(
                parent_turn_id=turn.turn_id,
                parent_run_id=turn.run_id,
                parent_node_id=target_child.parent_node_id,
                role_id=target_child.role_id,
                objective=request.message,
                relation="continuation",
                role_contract=target_child.role_contract,
            )
            runtime.retarget_operation(request.operation_id, continuation.child_turn_id)
            turn = turn.model_copy(
                update={
                    "child_turns": [*turn.child_turns, continuation],
                    "updated_at": utc_now(),
                }
            )
            self._persist_turn(turn)
            result = result.model_copy(
                update={"target_turn_id": continuation.child_turn_id}
            )
            return turn, result, continuation
        return turn, result, None

    def _child_execution_available(self) -> bool:
        """Return whether this process can execute a child Core Turn."""
        # Lightweight external agents can queue messages without running a child.
        return isinstance(self.main_agent, MainAgent) or (
            callable(getattr(self.main_agent, "_provider_tool_turn", None))
            and callable(getattr(self.main_agent, "_trim_transcript", None))
            and callable(getattr(self.main_agent, "_assistant_artifact", None))
            and hasattr(self.main_agent, "tools")
        )

    def _execute_child_followup(
        self,
        *,
        parent_turn: TurnSnapshot,
        child_turn_id: str,
        message: str,
    ) -> TurnSnapshot:
        """Execute an idle ChildTurn continuation in a namespaced checkpoint.

        The child keeps the parent Run identity for traceability, while its
        state, transcript, tool checkpoints and artifacts live below the
        parent run's ``child_turns`` directory. Parent state is updated only
        at child safe points through the event callback.
        """
        parent_root = self.run_store.load_run_paths(parent_turn.run_id).root
        child = next(
            item
            for item in parent_turn.child_turns
            if item.child_turn_id == child_turn_id
        )
        role_contract = self._resolve_child_role_contract(child)
        child_root = ChildTurnRuntime(parent_root).storage_root(child.child_turn_id)
        child_root.mkdir(parents=True, exist_ok=True)

        child_request, child_turn = self._create_child_turn(
            parent_root, child_root, parent_turn, child, message
        )
        run = _ChildRun(self, parent_turn, child_turn, child_root)
        context = self._child_context(
            parent_root, run, child, child_request, role_contract
        )
        run.start()
        produced = run.execute(context)
        return self._publish_child(parent_root, run, child, produced)

    def _create_child_turn(
        self,
        parent_root: Path,
        child_root: Path,
        parent_turn: TurnSnapshot,
        child: ChildTurnSnapshot,
        message: str,
    ) -> tuple[RequestEnvelope, TurnSnapshot]:
        child_request = RequestEnvelope(
            thread_id=child.child_thread_id,
            user_id=_read_parent_scope(parent_root, "user_id"),
            tenant_id=_read_parent_scope(parent_root, "tenant_id"),
            intent=f"child.{child.role_id}",
            user_query=message,
            conversation_context=[
                {
                    "role": "parent_turn",
                    "turn_id": parent_turn.turn_id,
                    "run_id": parent_turn.run_id,
                    "child_turn_id": child.child_turn_id,
                }
            ],
        )
        child_config = TurnConfig(
            task_type="regular",
            execution_mode="core",
            hook_config=parent_turn.config.hook_config or HookConfig(),
            follow_up_config=parent_turn.config.follow_up_config or FollowUpConfig(),
            child_turn_config=parent_turn.config.child_turn_config,
            compact_config=parent_turn.config.compact_config,
            selection=TaskSelection(
                task_type="regular",
                execution_mode="core",
                reason_codes=["child_followup_task"],
                requires_persistence=True,
            ),
        )
        child_turn = TurnSnapshot(
            turn_id=child.child_turn_id,
            run_id=parent_turn.run_id,
            thread_id=child.child_thread_id,
            request_id=child_request.request_id,
            user_id=child_request.user_id,
            tenant_id=child_request.tenant_id,
            task_type="regular",
            execution_mode="core",
            status="running",
            config=child_config,
            config_hash=self._config_hash(child_config),
            task_selection=child_config.selection,
            deadline_at=parent_turn.deadline_at,
        )
        write_json(
            child_root / "request.json", compact_persisted_request(child_request)
        )
        write_json(child_root / "turn_state.json", child_turn.model_dump(mode="json"))
        return child_request, child_turn

    def _child_context(
        self,
        parent_root: Path,
        run: _ChildRun,
        child: ChildTurnSnapshot,
        child_request: RequestEnvelope,
        role_contract: RoleContract,
    ) -> TurnContext:
        parent_turn = run.parent
        child_turn = run.turn
        child_root = run.root
        child_config = child_turn.config
        observe_child = run.observe
        child_context = TurnContext(
            request=child_request,
            decision=RequestIntakeDecision(
                status="accepted",
                request_kind="conversation",
                recommended_mode="core",
                intent=child_request.intent,
                confidence=1.0,
            ),
            run_id=parent_turn.run_id,
            thread_id=child.child_thread_id,
            turn=child_turn,
            config=child_config,
            run_store=self.run_store,
            main_agent=self.main_agent,
            event_callback=observe_child,
            storage_root=child_root,
            parent_turn_id=parent_turn.turn_id,
            child_role_id=child.role_id,
            role_contract=role_contract,
            approval_store=HumanApprovalStore(parent_root / "approvals.jsonl"),
            deadline_at=self._monotonic_deadline(parent_turn.deadline_at),
        )
        child_context.hook_runtime = self.hook_runtime.clone(
            policy=child_config.hook_config.policy
            if child_config.hook_config
            else None,
            emitter=lambda event_type, payload: observe_child(
                {
                    "event_type": event_type,
                    "payload": payload,
                    "message": payload.get("message"),
                }
            ),
        )
        child_context.follow_up_runtime = FollowUpRuntime(
            root=child_root,
            run_id=parent_turn.run_id,
            turn_id=child_turn.turn_id,
            config=child_config.follow_up_config,
            emitter=lambda event_type, payload: observe_child(
                {
                    "event_type": event_type,
                    "payload": payload,
                }
            ),
        )
        child_context.follow_up_runtime.bind_execution(
            task_type="regular",
            execution_mode="core",
        )
        return child_context

    def _publish_child(
        self,
        parent_root: Path,
        run: _ChildRun,
        child: ChildTurnSnapshot,
        outcome_artifact_ids: list[str],
    ) -> TurnSnapshot:
        child_root = run.root
        child_turn = run.turn
        event_turn = run.parent
        persisted_child_state = read_json(child_root / "turn_state.json")
        persisted_child_main_state = read_json(child_root / "main_agent_state.json")
        child_artifact_ids = (
            list(cast(Iterable[str], persisted_child_main_state.get("artifact_ids")))
            if isinstance(persisted_child_main_state, dict)
            else []
        )
        child_artifact_ids = list(
            dict.fromkeys([*child_artifact_ids, *outcome_artifact_ids])
        )
        child_continuation = (
            persisted_child_state.get("continuation")
            if isinstance(persisted_child_state, dict)
            else None
        )
        parent_request_payload = read_json(parent_root / "request.json") or {}
        if isinstance(parent_request_payload, dict) and isinstance(
            parent_request_payload.get("request"), dict
        ):
            parent_request_payload = parent_request_payload["request"]
        parent_request = RequestEnvelope.model_validate(parent_request_payload)
        project_child_artifacts(
            parent_root=parent_root,
            parent_turn=event_turn,
            child=child,
            artifact_ids=child_artifact_ids,
            parent_request=parent_request,
        )
        ChildTurnRuntime(parent_root).update(
            child_turn.turn_id,
            status=child_turn.status,
            artifact_ids=child_artifact_ids,
            usage=dict(child_turn.usage),
            continuation=child_continuation,
            sequence=child_turn.sequence,
            last_event_id=child_turn.last_event_id,
        )
        child_projection = next(
            item
            for item in event_turn.child_turns
            if item.child_turn_id == child_turn.turn_id
        ).model_copy(
            update={
                "status": child_turn.status,
                "artifact_ids": child_artifact_ids,
                "usage": dict(child_turn.usage),
                "continuation": child_continuation,
                "sequence": child_turn.sequence,
                "last_event_id": child_turn.last_event_id,
                "updated_at": utc_now(),
            }
        )
        updated_children = [
            child_projection if item.child_turn_id == child_turn.turn_id else item
            for item in event_turn.child_turns
        ]
        event_turn = event_turn.model_copy(
            update={"child_turns": updated_children, "updated_at": utc_now()}
        )
        self._persist_turn(event_turn)
        return event_turn

    def _resolve_child_role_contract(self, child: ChildTurnSnapshot) -> RoleContract:
        """Resolve the immutable contract used by a ChildTurn Core executor."""
        if child.role_contract:
            return RoleContract.model_validate(child.role_contract)
        return self.role_registry.get(child.role_id)


def _followup_rejection(
    turn: TurnSnapshot, request: FollowupTaskRequest
) -> FollowupTaskResult | None:
    if request.parent_turn_id != turn.turn_id:
        return FollowupTaskResult(
            target_child_turn_id=request.target_child_turn_id,
            accepted=False,
            delivery="rejected",
            reason="父 Turn 与请求的追问不匹配。",
        )
    target_child = next(
        (
            item
            for item in turn.child_turns
            if item.child_turn_id == request.target_child_turn_id
        ),
        None,
    )
    if target_child is not None and request.target_agent_id not in {
        target_child.role_id,
        target_child.parent_node_id,
    }:
        return FollowupTaskResult(
            target_child_turn_id=request.target_child_turn_id,
            accepted=False,
            delivery="rejected",
            reason="目标 Agent 与 ChildTurn 角色不匹配。",
        )
    return None


def _read_parent_scope(
    root: Path, field: Literal["user_id", "tenant_id"]
) -> str | None:
    payload = read_json(root / "request.json")
    return cast(dict[str, str | None], payload).get(field) if payload else None


@dataclass
class _ChildRun:
    runner: TurnChildren
    parent: TurnSnapshot
    turn: TurnSnapshot
    root: Path

    def observe(self, event: dict[str, object]) -> None:
        self._publish_event(str(event.get("event_type") or "child_event"), event)

    def start(self) -> None:
        self._publish_event("child_turn_started", {"message": "ChildTurn 追问已开始。"})

    def _publish_event(self, event_type: str, event: dict[str, object]) -> None:
        self.turn, canonical = self.runner._record_child_event(
            child_root=self.root,
            child_turn=self.turn,
            event_type=event_type,
            source_event=event,
        )
        self.parent = self.runner._append_child_event(
            self.parent, self.turn, event_type, source_event=canonical
        )

    def execute(self, child_context: TurnContext) -> list[str]:
        parent_turn = self.parent
        previous_event_turn_id = self.runner.main_agent._event_turn_ids.get(
            parent_turn.run_id
        )
        self.runner.main_agent._event_turn_ids[parent_turn.run_id] = self.turn.turn_id
        outcome_artifact_ids: list[str] = []
        try:
            with isolate_turn_task("turn.child", self._record_failure):
                executor = CoreLoopExecutor(self.runner.main_agent)
                outcome = executor.execute(child_context)
                while outcome.status == "running":
                    child_context.resume = True
                    outcome = executor.execute(child_context)
                outcome_artifact_ids = list(outcome.artifact_ids)
                self._complete(outcome)
        finally:
            if previous_event_turn_id is None:
                self.runner.main_agent._event_turn_ids.pop(parent_turn.run_id, None)
            else:
                self.runner.main_agent._event_turn_ids[parent_turn.run_id] = (
                    previous_event_turn_id
                )
        return outcome_artifact_ids

    def _complete(self, outcome: TaskOutcome) -> None:
        child_status = outcome.status
        self.turn = self.turn.model_copy(
            update={
                "status": child_status,
                "artifact_ids": list(outcome.artifact_ids),
                "usage": dict(outcome.usage),
                "continuation": outcome.continuation,
                "updated_at": utc_now(),
            }
        )
        write_json(self.root / "turn_state.json", self.turn.model_dump(mode="json"))
        self.parent = self.runner._append_child_event(
            self.parent,
            self.turn,
            "child_turn_completed"
            if child_status == "completed"
            else "child_turn_finished",
            source_event={
                "status": child_status,
                "artifact_ids": list(outcome.artifact_ids),
                "continuation": outcome.continuation,
            },
        )

    def _record_failure(self, exc: Exception) -> None:
        self.turn = self.turn.model_copy(
            update={
                "status": "failed",
                "continuation": {
                    "source": "child_execution",
                    "error": f"{exc.__class__.__name__}: {exc}",
                },
                "updated_at": utc_now(),
            }
        )
        write_json(self.root / "turn_state.json", self.turn.model_dump(mode="json"))
        self.parent = self.runner._append_child_event(
            self.parent,
            self.turn,
            "child_turn_failed",
            source_event={"error": f"{exc.__class__.__name__}: {exc}"},
        )


def _emit_result(
    emit_followup: Callable[[str, dict[str, object]], None], result: FollowupTaskResult
) -> None:
    emit_followup(
        "followup_task_result",
        {
            "target_child_turn_id": result.target_child_turn_id,
            "target_turn_id": result.target_turn_id,
            "accepted": result.accepted,
            "delivery": result.delivery,
            "duplicate": result.duplicate,
            "reason": result.reason,
        },
    )
