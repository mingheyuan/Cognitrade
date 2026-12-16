from __future__ import annotations

from collections.abc import Callable
from time import monotonic
from typing import Any, Protocol

from research_system.common.records import parse_optional_record
from research_system.runtime.event_store import (
    append_canonical_event,
)
from research_system.runtime.follow_up import FollowUpRuntime
from research_system.runtime.hooks import (
    StopHookInput,
    StopHookOutcome,
)
from research_system.runtime.roles import ChildTurnRuntime
from research_system.runtime.storage.jsonl import (
    read_json,
    write_json,
)
from research_system.runtime.turn_context import TurnContext, TurnStepExecutor
from research_system.schemas.events import EventEnvelope
from research_system.schemas.execution_graph import ExecutionNode
from research_system.schemas.execution_runtime import (
    ExecutionRunResult,
    ExecutionRunSnapshot,
    GraphStepOutcome,
)
from research_system.schemas.turn_runtime import (
    ChildTurnSnapshot,
    HookConfig,
    TaskOutcome,
    TurnTaskType,
)


class GraphRunnerAdapter(Protocol):
    def step(self, context: TurnContext) -> GraphStepOutcome | ExecutionRunResult: ...


class GraphExecutor:
    """Optional Graph step executor mounted inside RegularExecutor."""

    def __init__(
        self,
        adapter: GraphRunnerAdapter,
        child_projector: Callable[[TurnContext, ExecutionRunResult], list[str]]
        | None = None,
    ) -> None:
        self.adapter = adapter
        self.child_projector = child_projector

    def execute(self, context: TurnContext) -> TaskOutcome:
        delivered_nodes = self._inject_running_child_followups(context)
        step = self.adapter.step(context)
        if isinstance(step, GraphStepOutcome):
            graph_step = step
            result = step.result
        else:
            graph_step = None
            result = step
        if delivered_nodes:
            self._clear_injected_followups(context, result, delivered_nodes)
        snapshot = result.snapshot
        child_turn_ids = (
            self.child_projector(context, result)
            if self.child_projector is not None
            else []
        )
        outcome = TaskOutcome(
            execution_mode="graph",
            status="running"
            if graph_step is not None and graph_step.should_continue
            else snapshot.status,
            result=result,
            graph_state_ref=str(context.root / "execution_snapshot.json"),
            artifact_ids=list(result.artifact_ids),
            final_artifact_ids=list(result.final_artifact_ids),
            pending_approval_ids=list(result.snapshot.pending_approval_ids),
            child_turn_ids=child_turn_ids,
        )
        return self._apply_subagent_stop_hooks(context, outcome)

    @staticmethod
    def _inject_running_child_followups(
        context: TurnContext,
    ) -> dict[str, list[dict[str, str | None]]]:
        """Deliver running-child mailbox items at a Graph safe point."""
        runtime = context.follow_up_runtime
        if runtime is None:
            return {}
        payload = parse_optional_record(read_json(context.root / "execution_snapshot.json"))
        if payload is None:
            return {}
        snapshot = ExecutionRunSnapshot.model_validate(payload)
        child_by_id = {item.child_turn_id: item for item in context.turn.child_turns}
        nodes_by_id = {node.node_id: node for node in snapshot.graph.nodes}
        delivered: dict[str, list[dict[str, str | None]]] = {}
        for child_id, child in child_by_id.items():
            if child.status != "running" or not child.parent_node_id:
                continue
            node = nodes_by_id.get(child.parent_node_id)
            if node is None:
                continue
            items = runtime.deliver_for_turn(child_id)
            if not items:
                continue
            rows: list[dict[str, str | None]] = [
                {
                    "input_id": item.input_id,
                    "operation_id": item.operation_id,
                    "source": item.source,
                    "kind": item.kind,
                    "text": item.text,
                    "target_turn_id": child_id,
                }
                for item in items
            ]
            node.metadata = {
                **node.metadata,
                "pending_followups": [
                    *list(node.metadata.get("pending_followups") or []),
                    *rows,
                ],
            }
            delivered[node.node_id] = rows
            RegularExecutor._emit_runtime_event(
                context,
                "graph_child_followup_injected",
                node_id=node.node_id,
                child_turn_id=child_id,
                input_ids=[item["input_id"] for item in rows],
            )
        if delivered:
            write_json(
                context.root / "execution_snapshot.json",
                snapshot.model_dump(mode="json"),
            )
        return delivered

    @staticmethod
    def _clear_injected_followups(
        context: TurnContext,
        result: ExecutionRunResult,
        delivered_nodes: dict[str, list[dict[str, str | None]]],
    ) -> None:
        """Clear delivered metadata after GraphRunner persisted the safe point."""
        for node_id in delivered_nodes:
            node = next(
                (
                    item
                    for item in result.snapshot.graph.nodes
                    if item.node_id == node_id
                ),
                None,
            )
            if node is not None:
                node.metadata = {
                    key: value
                    for key, value in node.metadata.items()
                    if key != "pending_followups"
                }
        write_json(
            context.root / "execution_snapshot.json",
            result.snapshot.model_dump(mode="json"),
        )

    @staticmethod
    def _child_transcript_ref(context: TurnContext, child: ChildTurnSnapshot) -> str:
        """Create the durable transcript boundary owned by one Graph ChildTurn."""
        child_root = ChildTurnRuntime(context.root).storage_root(child.child_turn_id)
        child_root.mkdir(parents=True, exist_ok=True)
        transcript_path = child_root / "task_state.json"
        if not transcript_path.exists():
            write_json(
                transcript_path,
                {
                    "task_type": "regular",
                    "execution_mode": "graph",
                    "transcript": [],
                    "graph_state_ref": str(context.root / "execution_snapshot.json"),
                },
            )
        return str(transcript_path)

    @staticmethod
    def _apply_subagent_stop_hooks(
        context: TurnContext, outcome: TaskOutcome
    ) -> TaskOutcome:
        runtime = context.hook_runtime
        follow_up = context.follow_up_runtime
        # Injected step adapters can supply partial results.
        result = outcome.result
        snapshot = (
            result.snapshot
            if isinstance(result, ExecutionRunResult)
            else getattr(result, "snapshot", None)
        )
        if runtime is None or follow_up is None or snapshot is None:
            return outcome
        if not context.config.hook_config or not context.config.hook_config.enabled:
            return outcome
        processed = set(follow_up.state.subagent_stop_node_ids)
        child_by_node = {
            item.parent_node_id: item
            for item in context.turn.child_turns
            if item.parent_node_id
        }
        for node_id, node_state in snapshot.node_states.items():
            if node_id in processed or node_state.status not in {
                "completed",
                "failed",
                "cancelled",
                "timed_out",
                "gated",
            }:
                continue
            node = next(
                (item for item in snapshot.graph.nodes if item.node_id == node_id), None
            )
            child = child_by_node.get(node_id)
            if child is None:
                # SubagentStop is a ChildTurn lifecycle hook. A stale or
                # externally supplied Graph node must not be evaluated with
                # the Root Turn identity; Root completion is handled by Stop.
                continue
            hook_input = StopHookInput(
                session_id=context.thread_id,
                run_id=context.run_id,
                thread_id=child.child_thread_id,
                turn_id=child.child_turn_id,
                parent_turn_id=context.turn.turn_id,
                task_type=context.config.task_type,
                target="subagent_stop",
                agent_id=node_id,
                agent_type=_node_agent_type(node, node_id),
                agent_transcript_ref=GraphExecutor._child_transcript_ref(
                    context, child
                ),
                last_assistant_message=None,
            )
            decision = runtime.run_stop(
                hook_input,
                policy=context.config.hook_config.policy,
            )
            processed.add(node_id)
            follow_up.state = follow_up.state.model_copy(
                update={"subagent_stop_node_ids": sorted(processed)}
            )
            follow_up.persist()
            RegularExecutor._emit_runtime_event(
                context,
                "subagent_stop_evaluated",
                node_id=node_id,
                child_turn_id=hook_input.turn_id,
                should_block=decision.should_block,
                reason=decision.block_reason or decision.stop_reason,
            )
            if decision.should_block:
                return _block_child_stop(
                    context, outcome, follow_up, child, node_id, hook_input, decision
                )
        return outcome


class RegularExecutor:
    """The single RegularTask loop that selects an internal step executor."""

    def __init__(
        self,
        *,
        core_executor: TurnStepExecutor,
        graph_executor: TurnStepExecutor,
    ) -> None:
        self.core_executor = core_executor
        self.graph_executor = graph_executor

    def execute(self, context: TurnContext) -> TaskOutcome:
        if (
            context.deadline_at is not None
            and monotonic() >= context.deadline_at
            and context.last_result is not None
        ):
            return TaskOutcome(
                execution_mode=context.config.execution_mode,
                status="timed_out",
                result=context.last_result,
                error="Turn 在安全点超过了配置的超时时间。",
            )
        executor = (
            self.graph_executor
            if context.config.execution_mode == "graph"
            else self.core_executor
        )
        # The executor is a step provider.  RegularTask owns the only serial
        # loop and keeps the root Turn alive while a mode reports progress.
        while True:
            outcome = executor.execute(context)
            context.last_result = outcome.result
            if outcome.status != "running":
                break
            context.resume = True
        if context.config.execution_mode == "graph" and outcome.status in {
            "completed",
            "completed_partial",
            "gated",
        }:
            outcome = self._apply_graph_stop_hook(context, outcome)
        return outcome

    @staticmethod
    def _apply_graph_stop_hook(
        context: TurnContext, outcome: TaskOutcome
    ) -> TaskOutcome:
        runtime = context.hook_runtime
        if (
            runtime is None
            or not context.config.hook_config
            or not context.config.hook_config.enabled
        ):
            return outcome
        result = outcome.result
        if isinstance(result, ExecutionRunResult):
            message = result.snapshot.clarification_question or None
        else:
            # A custom graph executor might omit the clarification field or the snapshot.
            snapshot = getattr(result, "snapshot", None)
            message = None
            if snapshot is not None:
                message = (
                    str(getattr(snapshot, "clarification_question", None) or "") or None
                )
        hook_input = StopHookInput(
            session_id=context.thread_id,
            run_id=context.run_id,
            thread_id=context.thread_id,
            turn_id=context.turn.turn_id,
            task_type=context.config.task_type,
            target="stop",
            stop_hook_active=bool(
                context.follow_up_runtime and context.follow_up_runtime.stop_hook_active
            ),
            last_assistant_message=message,
        )
        hook_outcome = runtime.run_stop(
            hook_input,
            policy=context.config.hook_config.policy,
        )
        if not hook_outcome.should_block:
            return outcome
        return _block_graph_stop(
            context, outcome, hook_input, hook_outcome, context.config.hook_config
        )

    @staticmethod
    def _emit_runtime_event(
        context: TurnContext, event_type: str, **payload: Any
    ) -> None:
        """Persist an executor-owned event when no MainAgent emitter is involved."""
        root = context.root
        event = executor_event(context, event_type, payload)
        event = append_canonical_event(root / "execution_events.jsonl", event)
        if context.event_callback is not None:
            context.event_callback(event)


class RegularTask:
    """Root Turn task; Graph is a configured executor, not a second Task."""

    task_type: TurnTaskType = "regular"

    def __init__(self, executor: RegularExecutor) -> None:
        self.executor = executor

    def start(self, context: TurnContext) -> TaskOutcome:
        context.resume = False
        return self.executor.execute(context)

    def resume(self, context: TurnContext) -> TaskOutcome:
        context.resume = True
        return self.executor.execute(context)


def executor_event(
    context: TurnContext, event_type: str, payload: dict[str, object]
) -> dict[str, object]:
    return EventEnvelope.model_validate(
        {
            "event_type": event_type,
            "run_id": context.run_id,
            "thread_id": context.thread_id,
            "request_id": context.request.request_id,
            "user_id": context.request.user_id,
            "tenant_id": context.request.tenant_id,
            "turn_id": context.turn.turn_id,
            "task_type": context.config.task_type,
            "execution_mode": context.config.execution_mode,
            "sequence": 0,
            "actor": "regular_executor",
            "payload": payload,
        }
    ).model_dump(mode="json")


def _block_child_stop(
    context: TurnContext,
    outcome: TaskOutcome,
    follow_up: FollowUpRuntime,
    child: ChildTurnSnapshot,
    node_id: str,
    hook_input: StopHookInput,
    decision: StopHookOutcome,
) -> TaskOutcome:
    reason = decision.block_reason or "SubagentStop requested continuation."
    continuation = {
        "source": "subagent_stop",
        "node_id": node_id,
        "child_turn_id": hook_input.turn_id,
        "reason": reason,
        "resume_task_type": "review",
        "fragments": [
            item.model_dump(mode="json") for item in decision.continuation_fragments
        ],
    }
    follow_up.enqueue(
        source="hook",
        kind="hook_prompt",
        text=reason,
        target_turn_id=child.child_turn_id,
        operation_id=f"subagent-stop:{context.turn.turn_id}:{node_id}",
    )
    return outcome.model_copy(
        update={
            "status": "gated",
            "continuation": continuation,
            "reason_codes": [*outcome.reason_codes, "subagent_stop_blocked"],
        }
    )


def _block_graph_stop(
    context: TurnContext,
    outcome: TaskOutcome,
    hook_input: StopHookInput,
    hook_outcome: StopHookOutcome,
    hook_config: HookConfig,
) -> TaskOutcome:
    reason = hook_outcome.block_reason or "Graph completion requires continuation."
    continuation = {
        "source": "stop_hook",
        "target": hook_input.target,
        "reason": reason,
        "resume_task_type": "review",
        "fragments": [
            item.model_dump(mode="json") for item in hook_outcome.continuation_fragments
        ],
    }
    iteration = (
        context.follow_up_runtime.state.hook_iteration
        if context.follow_up_runtime
        else 0
    ) + 1
    max_iterations = hook_config.policy.max_stop_continuations
    if iteration > max_iterations:
        continuation.pop("resume_task_type", None)
        RegularExecutor._emit_runtime_event(
            context,
            "stop_hook_limit_exceeded",
            hook_iteration=iteration,
            max_stop_continuations=max_iterations,
            reason=reason,
        )
        return outcome.model_copy(
            update={
                "status": "gated",
                "continuation": continuation,
                "reason_codes": [*outcome.reason_codes, "stop_hook_limit_exceeded"],
            }
        )
    if context.follow_up_runtime is not None:
        context.follow_up_runtime.set_stop_hook_state(
            active=True,
            iteration=iteration,
            continuation=continuation,
        )
        context.follow_up_runtime.enqueue(
            source="hook",
            kind="hook_prompt",
            text=reason,
            operation_id=f"stop-hook:{context.turn.turn_id}:{iteration}",
        )
    RegularExecutor._emit_runtime_event(
        context,
        "stop_hook_blocked",
        reason=reason,
        continuation=continuation,
    )
    return outcome.model_copy(
        update={
            "status": "paused",
            "continuation": continuation,
            "reason_codes": [*outcome.reason_codes, "stop_hook_blocked"],
        }
    )


def _node_agent_type(node: object, node_id: str) -> str:
    if isinstance(node, ExecutionNode):
        return node.executor or node.capability or node_id
    # Custom adapters can omit either descriptor or the whole node.
    return str(
        getattr(node, "executor", None) or getattr(node, "capability", None) or node_id
    )
