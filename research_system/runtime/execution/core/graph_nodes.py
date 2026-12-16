"""Execute a frontier, preserve retry and cancellation order and commit successful attempts."""

from __future__ import annotations

from collections.abc import Callable
from concurrent.futures import FIRST_COMPLETED, Future, ThreadPoolExecutor, wait
from concurrent.futures import TimeoutError as FutureTimeoutError
from contextlib import ExitStack
from contextvars import copy_context
from threading import Event
from time import monotonic, perf_counter
from typing import Any, cast

from research_system.runtime.core.approvals import (
    approval_policy_fingerprint,
)
from research_system.runtime.event_store import (
    record_runtime_failure,
)
from research_system.runtime.execution.core import (
    graph_artifacts,
)
from research_system.runtime.execution.core.execution_context import (
    ExecutionNodeContext,
    GraphCancelledError,
    GraphExecutionError,
    GraphGovernanceError,
    GraphNodeTimeoutError,
    GraphTimedOutError,
)
from research_system.runtime.execution.core.graph_approvals import GovernedGraph
from research_system.runtime.execution.core.graph_events import (
    NodeOutcome,
    utc_now,
)
from research_system.schemas.artifacts import (
    ArtifactDraft,
    ArtifactRecord,
)
from research_system.schemas.execution_graph import (
    ExecutionNode,
)
from research_system.schemas.execution_runtime import (
    ExecutionRunSnapshot,
    NodeExecutionOutput,
    NodeExecutionState,
)
from research_system.schemas.state_machine import (
    NodeStatus,
    transition_status,
)


def execute_frontier(
    runner: GovernedGraph,
    snapshot: ExecutionRunSnapshot,
    frontier: list[ExecutionNode],
) -> list[NodeOutcome]:
    outcomes: list[NodeOutcome] = []
    control_error: GraphExecutionError | None = None
    with ThreadPoolExecutor(
        max_workers=min(len(frontier), snapshot.graph.governance.max_concurrency),
        thread_name_prefix="cognitrade-graph",
    ) as pool:
        futures: dict[Future[NodeOutcome], ExecutionNode] = {
            pool.submit(copy_context().run, _execute_node, runner, snapshot, node): node
            for node in frontier
        }
        pending = set(futures)
        while pending:
            control = runner._control()
            if runner._cancel_requested.is_set() or control.get("cancel_requested"):
                runner._cancel_requested.set()
                control_error = GraphCancelledError("run cancellation requested")
            elif (
                runner._active_deadline_at is not None
                and monotonic() >= runner._active_deadline_at
            ):
                control_error = GraphTimedOutError("turn timeout exceeded")
            if control_error is not None:
                with runner._lock:
                    for cancellation in runner._node_cancellations.values():
                        cancellation.set()
            done, pending = wait(pending, timeout=0.25, return_when=FIRST_COMPLETED)
            outcomes.extend(future.result() for future in done)
    # Do not launch recovery while an old worker still owns its transport.
    if control_error is not None:
        raise control_error
    order = {node.node_id: index for index, node in enumerate(frontier)}
    outcomes.sort(key=lambda item: order[item.node.node_id])
    return outcomes


def _execute_node(
    runner: GovernedGraph,
    snapshot: ExecutionRunSnapshot,
    node: ExecutionNode,
) -> NodeOutcome:
    cancellation = Event()
    with runner._lock:
        runner._node_cancellations[node.node_id] = cancellation
    state = snapshot.node_states[node.node_id].model_copy(deep=True)
    runner._set_node_status(state, "running")
    node.status = cast(
        NodeStatus,
        transition_status(scope="node", current=node.status, target="running"),
    )
    state.started_at = utc_now()
    _validate_node_authorization(runner, snapshot, node)
    inputs = graph_artifacts.select_input_artifacts(runner, snapshot, node)
    state.input_artifact_ids = [artifact.artifact_id for artifact in inputs]
    follow_up_messages = list(node.metadata.get("pending_followups") or ())
    runner._emit(
        "graph_node_started",
        node_id=node.node_id,
        input_artifact_ids=state.input_artifact_ids,
    )
    runner._emit(
        "agent_progress",
        node_id=node.node_id,
        actor=f"subagent:{node.node_id}",
        message=f"Subagent {node.capability} started.",
    )
    try:
        idempotent_output = runner._load_idempotency_output(snapshot, node)
        if idempotent_output is not None:
            _commit_reused(runner, snapshot, node, state, inputs, idempotent_output)
            runner._emit(
                "graph_node_idempotency_hit",
                node_id=node.node_id,
                idempotency_key=node.idempotency_key,
                output_artifact_ids=state.output_artifact_ids,
            )
            return NodeOutcome(node=node, state=state, output=idempotent_output)
        cached_output = runner._load_cached_output(snapshot, node, inputs)
        if cached_output is not None:
            _commit_reused(runner, snapshot, node, state, inputs, cached_output)
            runner._emit(
                "graph_node_cache_hit",
                node_id=node.node_id,
                output_artifact_ids=state.output_artifact_ids,
            )
            return NodeOutcome(node=node, state=state, output=cached_output)
        executor = runner.registry.resolve_executor(
            domain_id=snapshot.graph.domain_id,
            capability=str(node.capability),
            version=runner._node_domain_version(snapshot, node),
            subagent_type=str(node.executor or "").strip() or None,
        )

        return _attempt_node(
            runner,
            snapshot,
            node,
            state,
            inputs,
            cancellation,
            follow_up_messages,
            executor,
        )
    except GraphCancelledError as exc:
        runner._set_node_status(state, "cancelled")
        state.error = str(exc)
        state.completed_at = utc_now()
        node.status = cast(
            NodeStatus,
            transition_status(scope="node", current=node.status, target="cancelled"),
        )
        return NodeOutcome(node=node, state=state, error=exc)
    finally:
        with runner._lock:
            runner._node_cancellations.pop(node.node_id, None)


def _skill_runtime_for(
    runner: GovernedGraph,
    snapshot: ExecutionRunSnapshot,
    node: ExecutionNode,
) -> Any | None:
    if runner.skill_runtime_factory is None:
        return None
    return runner.skill_runtime_factory(
        snapshot.graph.domain_id,
        runner._node_domain_version(snapshot, node),
    )


def _node_timeout_seconds(node: ExecutionNode) -> float | None:
    raw = node.metadata.get("timeout_seconds")
    if raw is None:
        return None
    try:
        value = float(raw)
    except (TypeError, ValueError) as exc:
        # Legacy nonnumeric values do not set a node-specific timeout.
        record_runtime_failure("graph.node_timeout", exc)
        return None
    return value if value > 0 else None


def _execute_node_executor(
    executor: Callable[[ExecutionNodeContext], object],
    context: ExecutionNodeContext,
    *,
    timeout_seconds: float | None,
) -> object:
    if timeout_seconds is None:
        return executor(context)
    # Pack callables explicitly opt into cooperative cancellation.
    if not bool(getattr(executor, "supports_timeout", False)):
        raise GraphNodeTimeoutError("executor does not support a governed node timeout")
    pool = ThreadPoolExecutor(
        max_workers=1,
        thread_name_prefix="cognitrade-graph-node-timeout",
    )
    future = pool.submit(copy_context().run, executor, context)
    timed_out = False
    try:
        return future.result(timeout=timeout_seconds)
    except FutureTimeoutError as exc:
        future.cancel()
        context.cancellation.set()
        # Python cannot kill an already-running thread. Wait for a
        # cooperative executor to leave before GraphRunner reports the
        # failure, preventing retries or later nodes from overlapping it.
        timed_out = True
        pool.shutdown(wait=True, cancel_futures=True)
        raise GraphNodeTimeoutError(f"graph_node_timeout: {timeout_seconds}s") from exc
    finally:
        if not timed_out:
            pool.shutdown(wait=False, cancel_futures=True)


def _normalize_output(output: object) -> NodeExecutionOutput:
    match output:
        case NodeExecutionOutput():
            return output
        case ArtifactDraft():
            return NodeExecutionOutput(artifacts=[output])
        case list():
            return NodeExecutionOutput(
                artifacts=[
                    item
                    if isinstance(item, ArtifactDraft)
                    else ArtifactDraft.model_validate(item)
                    for item in output
                ]
            )
        case dict():
            if (
                "artifacts" in output
                or "usage" in output
                or "notes" in output
                or "messages" in output
                or "control_requests" in output
            ):
                return NodeExecutionOutput.model_validate(output)
            return NodeExecutionOutput(artifacts=[ArtifactDraft.model_validate(output)])
        case _:
            raise TypeError(f"unsupported capability output: {type(output).__name__}")


def _validate_node_authorization(
    runner: GovernedGraph,
    snapshot: ExecutionRunSnapshot,
    node: ExecutionNode,
) -> None:
    governance = snapshot.graph.governance
    if (
        governance.require_human_approval_for_high_risk
        and runner._node_requires_approval(node)
        and (
            not node.approval_id
            or not runner.approvals.validate(
                approval_id=node.approval_id,
                run_id=snapshot.run_id,
                node_id=node.node_id,
                capability=str(node.capability),
                graph_revision=snapshot.graph.revision,
                domain_id=snapshot.graph.domain_id,
                domain_version=str(snapshot.graph.metadata.get("domain_version") or "")
                or None,
                user_id=snapshot.user_id,
                tenant_id=snapshot.tenant_id,
                policy_fingerprint=approval_policy_fingerprint(snapshot.graph, node),
                require_binding=True,
            )
        )
    ):
        raise GraphGovernanceError(
            f"high-risk node requires current human approval: {node.node_id}"
        )


def _commit_reused(
    runner: GovernedGraph,
    snapshot: ExecutionRunSnapshot,
    node: ExecutionNode,
    state: NodeExecutionState,
    inputs: list[ArtifactRecord],
    output: NodeExecutionOutput,
) -> None:
    artifacts = graph_artifacts.commit_outputs(runner, snapshot, node, inputs, output)
    state.output_artifact_ids = [artifact.artifact_id for artifact in artifacts]
    state.usage = output.usage
    runner._set_node_status(state, "completed")
    state.completed_at = utc_now()
    node.status = cast(
        NodeStatus,
        transition_status(scope="node", current=node.status, target="completed"),
    )
    node.input_artifact_ids = list(state.input_artifact_ids)
    node.output_artifact_ids = list(state.output_artifact_ids)


def _attempt_node(
    runner: GovernedGraph,
    snapshot: ExecutionRunSnapshot,
    node: ExecutionNode,
    state: NodeExecutionState,
    inputs: list[ArtifactRecord],
    cancellation: Event,
    follow_up_messages: list[dict[str, object]],
    executor: Callable[[ExecutionNodeContext], object],
) -> NodeOutcome:
    last_error: Exception | None = None
    for attempt in range(state.attempt_count + 1, node.max_attempts + 1):
        state.attempt_count = attempt
        if runner._cancel_requested.is_set() or cancellation.is_set():
            raise GraphCancelledError(f"node cancelled: {node.node_id}")
        started = perf_counter()
        try:
            context = _execution_context(
                runner, snapshot, node, inputs, cancellation, follow_up_messages
            )
            raw_output = _execute_node_executor(
                executor,
                context,
                timeout_seconds=_node_timeout_seconds(node),
            )
            if runner._cancel_requested.is_set() or cancellation.is_set():
                raise GraphCancelledError(f"node cancelled: {node.node_id}")
            output = _normalize_output(raw_output)
            _apply_input_contract(runner, node, inputs, output)
            return _complete_node(
                runner, snapshot, node, state, inputs, output, attempt, started
            )
        except GraphCancelledError:
            raise
        except GraphNodeTimeoutError as exc:
            last_error = exc
            runner._emit(
                "graph_node_attempt_failed",
                node_id=node.node_id,
                attempt=attempt,
                error=f"{exc.__class__.__name__}: {exc}",
            )
            break
        except Exception as exc:  # noqa: BLE001 - A node attempt must record failure under its existing retry policy.
            record_runtime_failure("graph.node_attempt", exc)
            last_error = exc
            runner._emit(
                "graph_node_attempt_failed",
                node_id=node.node_id,
                attempt=attempt,
                error=f"{exc.__class__.__name__}: {exc}",
            )
            if attempt >= node.max_attempts:
                break
    runner._set_node_status(state, "failed")
    state.error = (
        f"{last_error.__class__.__name__}: {last_error}" if last_error else "unknown"
    )
    state.completed_at = utc_now()
    node.status = cast(
        NodeStatus,
        transition_status(scope="node", current=node.status, target="failed"),
    )
    node.attempt_count = state.attempt_count
    runner._emit("graph_node_failed", node_id=node.node_id, error=state.error)
    runner._emit(
        "agent_progress",
        node_id=node.node_id,
        actor=f"subagent:{node.node_id}",
        message=f"子 Agent {node.capability} 执行失败。",
    )
    return NodeOutcome(node=node, state=state, error=last_error)


def _execution_context(
    runner: GovernedGraph,
    snapshot: ExecutionRunSnapshot,
    node: ExecutionNode,
    inputs: list[ArtifactRecord],
    cancellation: Event,
    follow_up_messages: list[dict[str, object]],
) -> ExecutionNodeContext:
    injected_reason = runner._consume_failure_injection(
        "capability",
        str(node.capability),
    )
    if injected_reason:
        raise GraphExecutionError(
            f"injected capability failure for {node.capability}: {injected_reason}"
        )
    return ExecutionNodeContext(
        run_id=snapshot.run_id,
        thread_id=snapshot.thread_id,
        request_id=snapshot.request_id,
        user_id=snapshot.user_id,
        tenant_id=snapshot.tenant_id,
        graph=snapshot.graph,
        node=node,
        input_artifacts=inputs,
        artifact_board=runner.board,
        cache_root=runner.cache_root,
        cancellation=cancellation,
        deadline_at=min(
            runner._active_deadline_at or float("inf"),
            monotonic() + timeout
            if (timeout := _node_timeout_seconds(node)) is not None
            else float("inf"),
        ),
        tool_registry=runner.tool_registry,
        skill_runtime=_skill_runtime_for(runner, snapshot, node),
        memory_store=runner.memory_store,
        settings=runner.settings,
        llm_provider=runner.llm_provider,
        event_callback=runner.event_callback,
        turn_id=runner._turn_id,
        progress_observer=runner.progress_observer,
        progress_emitter=runner._emit_observer_progress,
        authorize_tool_call=lambda: graph_artifacts.authorize_tool_call(
            runner, snapshot
        ),
        tool_semaphore=runner._tool_semaphore,
        approval_store=runner.approvals,
        failure_injection=runner._consume_failure_injection,
        follow_up_messages=follow_up_messages,
    )


def _apply_input_contract(
    runner: GovernedGraph,
    node: ExecutionNode,
    inputs: list[ArtifactRecord],
    output: NodeExecutionOutput,
) -> None:
    input_contract = graph_artifacts.evaluate_method_input_contract(
        runner, node, inputs
    )
    if input_contract is not None:
        graph_artifacts.annotate_method_input_contract(output, input_contract)
        runner._emit(
            "method_input_contract_evaluated",
            node_id=node.node_id,
            capability=node.capability,
            status=input_contract["status"],
            missing_fields=input_contract["missing_fields"],
        )


def _complete_node(
    runner: GovernedGraph,
    snapshot: ExecutionRunSnapshot,
    node: ExecutionNode,
    state: NodeExecutionState,
    inputs: list[ArtifactRecord],
    output: NodeExecutionOutput,
    attempt: int,
    started: float,
) -> NodeOutcome:
    elapsed = perf_counter() - started
    output.usage.duration_seconds += elapsed
    state.usage = runner._add_usage(state.usage, output.usage)
    for message in output.messages:
        text = str(message or "").strip()
        if not text:
            continue
        runner._emit(
            "agent_progress",
            node_id=node.node_id,
            actor=f"subagent:{node.node_id}",
            message=text,
            attempt=attempt,
        )
    graph_artifacts.reserve_output_budget(runner, snapshot, node, output)
    with ExitStack() as rollback:
        rollback.callback(graph_artifacts.release_output_budget, runner, output)
        artifacts = graph_artifacts.commit_outputs(
            runner, snapshot, node, inputs, output
        )
        rollback.pop_all()
    state.output_artifact_ids = [artifact.artifact_id for artifact in artifacts]
    runner._set_node_status(state, "completed")
    state.completed_at = utc_now()
    node.status = cast(
        NodeStatus,
        transition_status(scope="node", current=node.status, target="completed"),
    )
    node.attempt_count = state.attempt_count
    node.input_artifact_ids = list(state.input_artifact_ids)
    node.output_artifact_ids = list(state.output_artifact_ids)
    runner._save_cached_output(snapshot, node, inputs, output)
    runner._save_idempotency_output(snapshot, node, output)
    runner._emit(
        "graph_node_completed",
        node_id=node.node_id,
        attempt=attempt,
        output_artifact_ids=state.output_artifact_ids,
        usage=output.usage.model_dump(mode="json"),
    )
    runner._emit(
        "agent_progress",
        node_id=node.node_id,
        actor=f"subagent:{node.node_id}",
        message=(
            f"Subagent {node.capability} completed and committed "
            f"{len(artifacts)} Artifact(s)."
        ),
        artifact_ids=state.output_artifact_ids,
    )
    return NodeOutcome(node=node, state=state, output=output)
