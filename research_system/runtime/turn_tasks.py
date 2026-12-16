from __future__ import annotations

from time import monotonic
from typing import cast

from research_system.runtime.storage.jsonl import (
    read_json,
)
from research_system.runtime.turn_context import TurnContext, TurnTask
from research_system.runtime.turn_regular import RegularExecutor, RegularTask
from research_system.runtime.turn_special import (
    CompactExecutor,
    ReviewExecutor,
    special_control_outcome,
)
from research_system.schemas.core_runtime import (
    RequestIntakeDecision,
)
from research_system.schemas.protocol import (
    RequestEnvelope,
)
from research_system.schemas.turn_runtime import (
    FollowUpConfig,
    GraphExecutorConfig,
    HookConfig,
    TaskOutcome,
    TaskSelection,
    TurnConfig,
    TurnExecutionMode,
    TurnTaskType,
)


class ReviewTask(RegularTask):
    """Review Task with a concrete artifact review step."""

    task_type: TurnTaskType = "review"

    def __init__(
        self, executor: RegularExecutor, review_executor: ReviewExecutor
    ) -> None:
        super().__init__(executor)
        self.review_executor = review_executor

    def start(self, context: TurnContext) -> TaskOutcome:
        return self._execute_guarded(context) or self.review_executor.execute(context)

    def resume(self, context: TurnContext) -> TaskOutcome:
        return self._execute_guarded(context) or self.review_executor.execute(context)

    @staticmethod
    def _execute_guarded(context: TurnContext) -> TaskOutcome | None:
        return _special_task_guard(context)


class CompactTask(RegularTask):
    """Compact Task with a concrete transcript checkpoint step."""

    task_type: TurnTaskType = "compact"

    def __init__(
        self, executor: RegularExecutor, compact_executor: CompactExecutor
    ) -> None:
        super().__init__(executor)
        self.compact_executor = compact_executor

    def start(self, context: TurnContext) -> TaskOutcome:
        return self._execute_guarded(context) or self.compact_executor.execute(context)

    def resume(self, context: TurnContext) -> TaskOutcome:
        return self._execute_guarded(context) or self.compact_executor.execute(context)

    @staticmethod
    def _execute_guarded(context: TurnContext) -> TaskOutcome | None:
        return _special_task_guard(context)


def _special_task_guard(context: TurnContext) -> TaskOutcome | None:
    """Apply root control and deadline checks before atomic special Tasks."""
    if context.deadline_at is not None and monotonic() >= context.deadline_at:
        return special_control_outcome(
            context,
            "timed_out",
            "Turn exceeded its configured timeout before the Task safe point.",
        )
    control = read_json(context.root / "execution_control.json")
    if isinstance(control, dict):
        if control.get("cancel_requested"):
            return special_control_outcome(
                context, "cancelled", "Turn cancellation requested."
            )
        if control.get("pause_requested"):
            return special_control_outcome(context, "paused", "Turn pause requested.")
    return None


class TaskFactory:
    """Select a real Task type and configure RegularExecutor execution."""

    @staticmethod
    def select(
        *,
        decision: RequestIntakeDecision,
        execution_mode: TurnExecutionMode,
        requested: TurnConfig | None = None,
        request: RequestEnvelope | None = None,
    ) -> TurnConfig:
        if requested is None and request is not None:
            requested = _task_from_request(request, execution_mode)
        if requested is not None:
            if requested.execution_mode != execution_mode:
                requested = requested.model_copy(
                    update={"execution_mode": execution_mode}
                )
            if execution_mode == "graph" and requested.task_type != "regular":
                # Graph is the RegularTask executor mounted inside the root
                # Turn. Review/compact continuations are selected from the
                # persisted TaskState, not encoded as a second Graph task.
                requested = requested.model_copy(update={"task_type": "regular"})
            if execution_mode == "graph" and requested.graph_config is None:
                requested = requested.model_copy(
                    update={
                        "graph_config": GraphExecutorConfig(graph_id=decision.domain_id)
                    }
                )
            if execution_mode == "graph" and decision.request_kind != "domain_task":
                raise ValueError("graph execution requires a domain task decision")
            return requested.model_copy(
                update={
                    "selection": requested.selection.model_copy(
                        update={
                            "task_type": requested.task_type,
                            "execution_mode": execution_mode,
                        }
                    )
                }
            )
        if execution_mode == "graph" and decision.request_kind != "domain_task":
            raise ValueError("graph execution requires a domain task decision")
        return _default_config(decision, execution_mode)

    @staticmethod
    def build(
        config: TurnConfig,
        regular: RegularTask,
        *,
        review_executor: ReviewExecutor,
        compact_executor: CompactExecutor,
        active_task_type: TurnTaskType | None = None,
    ) -> TurnTask:
        task_type = active_task_type or config.task_type
        if task_type == "review":
            return ReviewTask(regular.executor, review_executor)
        if task_type == "compact":
            return CompactTask(regular.executor, compact_executor)
        return regular


def _task_from_request(
    request: RequestEnvelope, execution_mode: TurnExecutionMode
) -> TurnConfig | None:
    raw_task_type = str(request.constraints.get("task_type") or "").strip()
    if raw_task_type == "review" or raw_task_type == "compact":
        return TurnConfig(
            task_type=cast(TurnTaskType, raw_task_type),
            execution_mode=execution_mode,
            selection=TaskSelection(
                task_type=cast(TurnTaskType, raw_task_type),
                execution_mode=execution_mode,
                reason_codes=[f"{raw_task_type}_task_requested"],
                requires_persistence=True,
            ),
        )
    return None


def _default_config(
    decision: RequestIntakeDecision, execution_mode: TurnExecutionMode
) -> TurnConfig:
    selection = TaskSelection(
        task_type="regular",
        execution_mode=execution_mode,
        reason_codes=[
            "graph_configured"
            if execution_mode == "graph"
            else "persistent_task_requested"
            if execution_mode == "task"
            else "regular_task"
        ],
        required_capabilities=list(decision.candidate_capabilities),
        graph_required=execution_mode == "graph",
        requires_persistence=execution_mode in {"task", "graph"},
        requires_approval=execution_mode == "graph",
    )
    return TurnConfig(
        task_type="regular",
        execution_mode=execution_mode,
        graph_config=(
            GraphExecutorConfig(graph_id=decision.domain_id)
            if execution_mode == "graph"
            else None
        ),
        hook_config=HookConfig(),
        follow_up_config=FollowUpConfig(),
        selection=selection,
    )
