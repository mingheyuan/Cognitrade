from __future__ import annotations

from typing import Any

from research_system.common.timeutil import utc_now
from research_system.runtime.core.artifact_board import ArtifactBoard
from research_system.runtime.event_store import (
    append_canonical_event,
)
from research_system.runtime.follow_up import FollowUpRuntime
from research_system.runtime.storage.jsonl import (
    append_jsonl,
    read_json,
    write_json,
)
from research_system.runtime.turn_context import TurnContext
from research_system.runtime.turn_regular import executor_event
from research_system.schemas.artifacts import (
    ArtifactProducer,
    ArtifactRecord,
)
from research_system.schemas.core_runtime import (
    MainAgentRunResult,
    MainAgentState,
)
from research_system.schemas.execution_graph import ExecutionGraph
from research_system.schemas.execution_runtime import (
    ExecutionRunResult,
    ExecutionRunSnapshot,
)
from research_system.schemas.state_machine import (
    RunStatus,
)
from research_system.schemas.turn_runtime import (
    TaskOutcome,
)


class ReviewExecutor:
    """Review the current Turn's active artifacts in the same lifecycle."""

    def execute(self, context: TurnContext) -> TaskOutcome:
        board = ArtifactBoard(context.root / "artifact_board.jsonl")
        board.bind_thread(context.thread_id)
        artifacts = _select_review_artifacts(context, board)
        findings = _review_findings(artifacts)
        verdict = "needs_review" if findings else "pass"
        status: RunStatus = "gated" if findings else "completed"
        reviewed_ids = [item.artifact_id for item in artifacts]
        review_artifact = board.add(
            _review_record(context, reviewed_ids, verdict, findings)
        )
        continuation = (
            {
                "source": "review",
                "reason": "审查发现问题，需要质量门禁作出决策。",
                "resume_task_type": "review",
                "review_artifact_id": review_artifact.artifact_id,
                "findings": findings,
            }
            if findings
            else None
        )
        if continuation and context.follow_up_runtime is not None:
            context.follow_up_runtime.state = (
                context.follow_up_runtime.state.model_copy(
                    update={"continuation": continuation}
                )
            )
            context.follow_up_runtime.persist()
        state = _special_state(
            context, status=status, artifact_ids=[review_artifact.artifact_id]
        )
        write_json(
            context.root / "main_agent_state.json", state.model_dump(mode="json")
        )
        _emit_special_event(
            context,
            "review_task_completed" if not findings else "review_task_gated",
            verdict=verdict,
            artifact_ids=reviewed_ids,
            findings=findings,
        )
        result: MainAgentRunResult | ExecutionRunResult = MainAgentRunResult(
            run_id=context.run_id,
            thread_id=context.thread_id,
            request_id=context.request.request_id,
            status=status,
            mode=context.config.execution_mode,
            intent=context.decision.intent,
            message=f"已审查 {len(reviewed_ids)} 个 artifact，结论为 {verdict}。",
            artifact_ids=[review_artifact.artifact_id],
            continuation=continuation,
            state=state,
        )
        if context.config.execution_mode == "graph":
            snapshot_payload = read_json(context.root / "execution_snapshot.json")
            if isinstance(snapshot_payload, dict):
                snapshot = ExecutionRunSnapshot.model_validate(snapshot_payload)
                result = ExecutionRunResult(
                    snapshot=snapshot,
                    artifact_ids=[review_artifact.artifact_id],
                    final_artifact_ids=[]
                    if findings
                    else [review_artifact.artifact_id],
                )
        return TaskOutcome(
            execution_mode=context.config.execution_mode,
            status=status,
            result=result,
            artifact_ids=[review_artifact.artifact_id],
            final_artifact_ids=[] if findings else [review_artifact.artifact_id],
            continuation=continuation,
            reason_codes=["review_required"] if findings else [],
        )


def _select_review_artifacts(
    context: TurnContext, board: ArtifactBoard
) -> list[ArtifactRecord]:
    requested_ids = {
        str(item).strip()
        for item in list(context.request.constraints.get("review_artifact_ids") or [])
        if str(item).strip()
    }
    artifacts = board.list_artifacts(
        thread_id=None, run_id=context.run_id, status="active"
    )
    if requested_ids:
        artifacts = [item for item in artifacts if item.artifact_id in requested_ids]
    return artifacts


def _review_findings(artifacts: list[ArtifactRecord]) -> list[dict[str, str]]:
    findings: list[dict[str, str]] = []
    for artifact in artifacts:
        if not artifact.content:
            findings.append(
                {"artifact_id": artifact.artifact_id, "finding": "empty_content"}
            )
        if not artifact.source_refs:
            findings.append(
                {"artifact_id": artifact.artifact_id, "finding": "missing_source_refs"}
            )
    return findings


def _review_record(
    context: TurnContext,
    reviewed_ids: list[str],
    verdict: str,
    findings: list[dict[str, str]],
) -> ArtifactRecord:
    return ArtifactRecord(
        artifact_type="review_result",
        schema_version="1",
        run_id=context.run_id,
        thread_id=context.thread_id,
        request_id=context.request.request_id,
        user_id=context.request.user_id,
        tenant_id=context.request.tenant_id,
        producer=ArtifactProducer(
            executor="turn_runner",
            capability="turn.review",
            responsibility_node_id="review_task",
        ),
        content={
            "verdict": verdict,
            "reviewed_artifact_ids": reviewed_ids,
            "findings": findings,
            "summary": f"已审查 {len(reviewed_ids)} 个有效 artifact。",
        },
        source_refs=[{"type": "artifact", "id": item} for item in reviewed_ids],
        parent_artifact_ids=reviewed_ids,
        confidence=1.0 if not findings else 0.5,
        risk_flags=[item["finding"] for item in findings],
    )


class CompactExecutor:
    """Compact transcript and mailbox state at a persisted Turn safe point."""

    def compact_transcript(
        self,
        context: TurnContext,
        *,
        transcript: list[dict[str, Any]],
        message: str | None,
    ) -> tuple[list[dict[str, Any]], int, str | None]:
        """Compact one context without ending the surrounding Task.

        The removed messages are archived separately so compaction changes the
        provider context only; it never deletes the audit trail.
        """
        task_runtime = context.follow_up_runtime
        if task_runtime is None:
            raise RuntimeError("context compaction requires FollowUpRuntime")
        hook_config = context.config.hook_config
        hook_runtime = (
            context.hook_runtime if hook_config and hook_config.enabled else None
        )
        compact_payload = {
            "run_id": context.run_id,
            "thread_id": context.thread_id,
            "turn_id": context.turn.turn_id,
            "task_type": context.config.task_type,
            "execution_mode": context.config.execution_mode,
            "transcript_ref": str(context.root / "task_state.json"),
        }
        if hook_runtime is not None:
            allowed, rewritten = hook_runtime.run_event("PreCompact", compact_payload)
            if not allowed:
                return (
                    transcript,
                    0,
                    str(
                        rewritten.get("_hook_block_reason")
                        or "PreCompact hook blocked context compaction."
                    ),
                )
        threshold = int(
            context.config.compact_config.context_threshold
            if context.config.compact_config is not None
            else 0
        )
        keep = max(8, threshold or 24)
        compacted = list(transcript[-keep:])
        removed = max(0, len(transcript) - len(compacted))
        if removed:
            append_jsonl(
                context.root / "compact_archive.jsonl",
                {
                    "run_id": context.run_id,
                    "turn_id": context.turn.turn_id,
                    "created_at": utc_now().isoformat(),
                    "removed_messages": list(transcript[:removed]),
                    "retained_messages": len(compacted),
                },
            )
        task_runtime.update_transcript(compacted, message=message)
        if hook_runtime is not None:
            allowed, rewritten = hook_runtime.run_event(
                "PostCompact",
                {
                    **compact_payload,
                    "removed_messages": removed,
                    "retained_messages": len(compacted),
                },
            )
            if not allowed:
                return (
                    compacted,
                    removed,
                    str(
                        rewritten.get("_hook_block_reason")
                        or "PostCompact hook blocked context compaction."
                    ),
                )
        return compacted, removed, None

    def execute(self, context: TurnContext) -> TaskOutcome:
        task_runtime = context.follow_up_runtime
        if task_runtime is None:
            raise RuntimeError("CompactTask requires FollowUpRuntime")
        state = task_runtime.state
        transcript = list(state.transcript)
        compacted, removed, error = self.compact_transcript(
            context,
            transcript=transcript,
            message=state.last_assistant_message,
        )
        if error:
            return self._blocked_outcome(context, task_runtime, error)
        continuation = {
            "source": "compact",
            "operation_id": f"compact:{context.turn.turn_id}:{task_runtime.state.follow_up_count}",
            "resume_task_type": "regular",
            "execution_mode": context.config.execution_mode,
            "removed_messages": removed,
            "retained_messages": len(compacted),
        }
        task_runtime.state = task_runtime.state.model_copy(
            update={
                "task_type": "regular",
                "continuation": continuation,
                "compact_before_continue": True,
            }
        )
        task_runtime.persist()
        # Compaction is a checkpoint, not the end of the user's Turn. The
        # next resume restores this state and TaskFactory switches back to the
        # original RegularTask within the same TurnSnapshot.
        main_state = _special_state(context, status="paused")
        main_state = main_state.model_copy(update={"transcript": compacted})
        write_json(
            context.root / "main_agent_state.json", main_state.model_dump(mode="json")
        )
        _emit_special_event(
            context,
            "compact_task_completed",
            removed_messages=removed,
            retained_messages=len(compacted),
            continuation=continuation,
        )
        result = MainAgentRunResult(
            run_id=context.run_id,
            thread_id=context.thread_id,
            request_id=context.request.request_id,
            status=main_state.status,
            mode=context.config.execution_mode,
            intent=context.decision.intent,
            message=f"Turn 上下文已压缩，保留 {len(compacted)} 条消息；原任务可以恢复。",
            state=main_state,
            continuation=continuation,
        )
        return TaskOutcome(
            execution_mode=context.config.execution_mode,
            status=main_state.status,
            result=result,
            continuation=continuation,
        )

    @staticmethod
    def _blocked_outcome(
        context: TurnContext,
        task_runtime: FollowUpRuntime,
        reason: str,
    ) -> TaskOutcome:
        continuation = {"source": "compact_hook", "reason": reason}
        main_state = _special_state(context, status="gated")
        main_state = main_state.model_copy(
            update={"error": reason, "continuation": continuation}
        )
        task_runtime.state = task_runtime.state.model_copy(
            update={"continuation": continuation}
        )
        task_runtime.persist()
        write_json(
            context.root / "main_agent_state.json", main_state.model_dump(mode="json")
        )
        _emit_special_event(context, "compact_task_blocked", reason=reason)
        result = MainAgentRunResult(
            run_id=context.run_id,
            thread_id=context.thread_id,
            request_id=context.request.request_id,
            status="gated",
            mode=context.config.execution_mode,
            intent=context.decision.intent,
            message=reason,
            continuation=main_state.continuation,
            state=main_state,
        )
        return TaskOutcome(
            execution_mode=context.config.execution_mode,
            status="gated",
            result=result,
            continuation=main_state.continuation,
            reason_codes=["compact_hook_blocked"],
            error=reason,
        )


def _special_state(
    context: TurnContext,
    *,
    status: RunStatus,
    artifact_ids: list[str] | None = None,
) -> MainAgentState:
    payload = read_json(context.root / "main_agent_state.json")
    if isinstance(payload, dict):
        state = MainAgentState.model_validate(payload)
        return state.model_copy(
            update={
                "status": status,
                "mode": context.config.execution_mode,
                "intent": context.decision.intent,
                "request_kind": context.decision.request_kind,
                "artifact_ids": list(artifact_ids or state.artifact_ids),
                "updated_at": utc_now(),
            }
        )
    return MainAgentState(
        run_id=context.run_id,
        thread_id=context.thread_id,
        request_id=context.request.request_id,
        status=status,
        mode=context.config.execution_mode,
        intent=context.decision.intent,
        request_kind=context.decision.request_kind,
        artifact_ids=list(artifact_ids) if artifact_ids is not None else [],
    )


def special_control_outcome(
    context: TurnContext,
    status: RunStatus,
    reason: str,
) -> TaskOutcome:
    """Return a normalized result when a special Task reaches a control point."""
    state = _special_state(context, status=status)
    if status in {"cancelled", "timed_out", "failed"}:
        state = state.model_copy(update={"error": reason})
    write_json(context.root / "main_agent_state.json", state.model_dump(mode="json"))
    if context.config.execution_mode == "graph":
        payload = read_json(context.root / "execution_snapshot.json")
        if isinstance(payload, dict):
            graph_result = ExecutionRunResult(
                snapshot=ExecutionRunSnapshot.model_validate(payload)
            )
        else:
            graph_result = ExecutionRunResult(
                snapshot=ExecutionRunSnapshot(
                    run_id=context.run_id,
                    thread_id=context.thread_id,
                    request_id=context.request.request_id,
                    graph=context.graph
                    or ExecutionGraph(
                        domain_id=context.decision.domain_id or "unknown",
                        objective=context.request.user_query,
                    ),
                    status=status,
                )
            )
        result: Any = graph_result
        pending_approval_ids = list(graph_result.snapshot.pending_approval_ids)
    else:
        result = MainAgentRunResult(
            run_id=context.run_id,
            thread_id=context.thread_id,
            request_id=context.request.request_id,
            status=status,
            mode=context.config.execution_mode,
            intent=context.decision.intent,
            message=reason,
            continuation={"source": "turn_control", "reason": reason},
            state=state,
        )
        pending_approval_ids = list(state.pending_approval_ids)
    _emit_special_event(context, f"{status}_task_controlled", reason=reason)
    return TaskOutcome(
        execution_mode=context.config.execution_mode,
        status=status,
        result=result,
        pending_approval_ids=pending_approval_ids,
        error=reason if status in {"cancelled", "timed_out", "failed"} else None,
    )


def _emit_special_event(context: TurnContext, event_type: str, **payload: Any) -> None:
    event = executor_event(context, event_type, payload)
    event = append_canonical_event(context.root / "execution_events.jsonl", event)
    if context.event_callback is not None:
        context.event_callback(event)
