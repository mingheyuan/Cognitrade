"""Public entry points for domain planning, requests and graph execution."""

from __future__ import annotations

from collections.abc import Callable
from threading import RLock
from typing import TYPE_CHECKING, cast

from research_system.common.records import parse_required_record
from research_system.runtime.agent_catalog import AgentCatalog
from research_system.runtime.agent_clarification import RequestClarification
from research_system.runtime.agent_recovery import RunRecovery
from research_system.runtime.agent_requests import (
    EventCallback,
    add_request_fields,
    domain_intake,
    domain_plan,
    graph_request_fields,
    initial_plan,
    intake_record,
    parse_graph_input,
    parse_turn_children,
    read_run_fields,
    write_core_request,
)
from research_system.runtime.core.artifact_board import ArtifactBoard
from research_system.runtime.core.id_utils import generate_ulid
from research_system.runtime.core.main_agent import MainAgent, MainAgentPlanRole
from research_system.runtime.core.tool_registry import (
    build_core_tool_registry,
    register_domain_pack_tools,
    register_mcp_tools,
)
from research_system.runtime.domain_packs.registry import DomainPackRegistry
from research_system.runtime.domain_packs.skill_runtime import PackSkillRuntime
from research_system.runtime.event_store import (
    record_runtime_failure,
)
from research_system.runtime.execution.core.graph_runner import ExecutionGraphRunner
from research_system.runtime.intake.request_intake import RequestIntakeService
from research_system.runtime.planning.capability_planner import (
    CapabilityDynamicPlanner,
    CapabilityPlanner,
)
from research_system.runtime.platform.settings import Settings
from research_system.runtime.presentation.display import (
    runtime_status_message,
)
from research_system.runtime.providers.codex_provider import CodexProvider
from research_system.runtime.providers.provider_registry import ProviderRegistry
from research_system.runtime.storage.jsonl import read_json, write_json
from research_system.runtime.storage.runs.run_store import (
    RunStore,
    compact_persisted_request,
)
from research_system.runtime.turn_runner import TurnContext, TurnRunner
from research_system.schemas.artifacts import ArtifactDraft
from research_system.schemas.core_runtime import (
    RequestIntakeDecision,
)
from research_system.schemas.domain_pack import (
    CapabilityPlanningRequest,
)
from research_system.schemas.execution_graph import ExecutionGraph, ExecutionGraphPatch
from research_system.schemas.execution_runtime import (
    ExecutionRunResult,
    ExecutionRunSnapshot,
    GraphStepOutcome,
)
from research_system.schemas.protocol import (
    ProgressState,
    RequestEnvelope,
    ResponseEnvelope,
    ResponseStatus,
)
from research_system.schemas.state_machine import RUN_TERMINAL_STATUSES
from research_system.schemas.turn_runtime import TurnConfig, TurnExecutionMode
from research_system.services.memory.layers import LayeredMemoryStore

if TYPE_CHECKING:
    from research_system.adapters.storage.qdrant_adapter import QdrantAdapter

_DELIVERY_STATUSES = frozenset(
    {"completed", "completed_partial", "gated", "failed", "cancelled", "timed_out"}
)


class _AgentOSGraphRunnerAdapter:
    """Adapt the existing Graph request implementation to GraphExecutor."""

    def __init__(self, agent_os: AgentOS) -> None:
        self.agent_os = agent_os

    def step(self, context: TurnContext) -> GraphStepOutcome | ExecutionRunResult:
        if context.recovery_continuation:
            context.recovery_continuation = False
            return self.agent_os._recover_graph_task(
                context.run_id,
                thread_id=context.thread_id,
                event_callback=context.event_callback,
                deadline_at=context.deadline_at,
                step=True,
            )
        if context.worker_restart_recovery:
            context.worker_restart_recovery = False
            return self.agent_os._recover_graph_worker_task(
                context.run_id,
                thread_id=context.thread_id,
                event_callback=context.event_callback,
                deadline_at=context.deadline_at,
                step=True,
            )
        if context.resume:
            if context.rerun_from:
                rerun_from = context.rerun_from
                # A rerun is a one-time graph mutation.  The enclosing
                # RegularExecutor may call us again for the next frontier;
                # those calls must resume the prepared snapshot instead of
                # invalidating the same node repeatedly.
                context.rerun_from = None
                return self.agent_os._rerun_graph_task(
                    context.run_id,
                    rerun_from,
                    thread_id=context.thread_id,
                    event_callback=context.event_callback,
                    deadline_at=context.deadline_at,
                    step=True,
                )
            return self.agent_os._resume_graph_task(
                context.run_id,
                thread_id=context.thread_id,
                event_callback=context.event_callback,
                deadline_at=context.deadline_at,
                step=True,
            )
        if context.graph is not None:
            return self.agent_os._execute_prebuilt_graph(context)
        return self.agent_os._execute_graph_task(
            context.request,
            run_id=context.run_id,
            turn_id=context.turn.turn_id,
            intake_decision=context.decision,
            event_callback=context.event_callback,
            deadline_at=context.deadline_at,
            step=True,
        )


class AgentOS(AgentCatalog, RequestClarification, RunRecovery):
    """Public domain-neutral API for capability planning and graph execution."""

    def __init__(self, settings: Settings) -> None:
        self.settings = settings
        self.registry = DomainPackRegistry.load(
            settings.domain_packs_root,
            require_integrity=settings.domain_pack_require_integrity,
            trusted_digests=settings.domain_pack_trusted_digests,
        )
        self.planner = CapabilityPlanner(self.registry)
        self.provider = ProviderRegistry(settings).default()
        self.request_intake = RequestIntakeService(
            self.registry, llm_provider=self.provider
        )
        self.run_store = RunStore(settings.runs_root)
        memory_retrieval_backend = self._memory_retrieval_backend()
        self.memory = LayeredMemoryStore(
            settings.memory_root / "agent_os",
            retrieval_backend=memory_retrieval_backend,
        )
        self.tool_registry = register_mcp_tools(
            register_domain_pack_tools(
                build_core_tool_registry(settings=settings),
                self.registry,
            ),
            settings=settings,
        )
        self.main_agent = MainAgent(
            settings=settings,
            run_store=self.run_store,
            memory_store=self.memory,
            llm_provider=self.provider,
            tool_registry=self.tool_registry,
        )
        self.dynamic_planner = CapabilityDynamicPlanner(self.planner)
        self.plan_agent = MainAgentPlanRole(self.dynamic_planner)
        self._active: dict[str, ExecutionGraphRunner] = {}
        self._prepared_run_ids: set[str] = set()
        self._starting_prepared_run_ids: set[str] = set()
        self._resolved_request_preflight: (
            Callable[[RequestEnvelope], RequestEnvelope] | None
        ) = None
        self._continuation_preflight = None
        self._lock = RLock()
        self.turn_runner = TurnRunner(
            run_store=self.run_store,
            main_agent=self.main_agent,
            graph_adapter=_AgentOSGraphRunnerAdapter(self),
            timeout_seconds=float(settings.run_timeout_seconds),
        )

    def bind_resolved_request_preflight(
        self, callback: Callable[[RequestEnvelope], RequestEnvelope]
    ) -> None:
        """Bind a domain-neutral preflight applied after intake resolution."""

        self._resolved_request_preflight = callback

    def bind_continuation_preflight(
        self, callback: Callable[[RequestEnvelope], None]
    ) -> None:
        """Bind read-only admission before resuming any persisted execution.

        The owning domain validates fixed inputs; Core must do this before
        completed nodes, idempotent receipts or cached outputs can be reused.
        Reading/replaying existing artifacts deliberately does not call it.
        """
        self._continuation_preflight = callback

    def _memory_retrieval_backend(self) -> QdrantAdapter | None:
        # Injected providers can omit this capability declaration.
        embeds = (
            self.provider.supports_embeddings
            if type(self.provider) is CodexProvider
            else getattr(self.provider, "supports_embeddings", True)
        )
        if not embeds:
            # Do not mix legacy semantic vectors with synthetic hash vectors.
            # LayeredMemoryStore retains its lexical source-of-truth path.
            return None
        if not (self.settings.memory_vector_search_enabled or self.settings.qdrant_url):
            return None
        try:
            from research_system.adapters.storage.qdrant_adapter import QdrantAdapter

            return QdrantAdapter(
                self.settings,
                embedding_provider=self.provider,
            )
        except Exception as exc:  # noqa: BLE001 - Optional vector storage may fail independently of the JSONL store.
            record_runtime_failure("memory.connect", exc)
            # JSONL remains the source of truth and LayeredMemoryStore falls
            # back to lexical retrieval when the optional index is unavailable.
            return None

    def run_domain(
        self,
        *,
        domain_id: str,
        objective: str,
        input_artifacts: list[ArtifactDraft],
        required_artifact_types: list[str] | None = None,
        preferred_capabilities: list[str] | None = None,
        run_id: str | None = None,
        user_id: str | None = None,
        tenant_id: str | None = None,
        event_callback: EventCallback | None = None,
    ) -> ExecutionRunResult:
        manifest = self.registry.get(domain_id)
        required = (
            list(required_artifact_types)
            if required_artifact_types
            else [contract.artifact_type for contract in manifest.report_contracts]
        )
        request = RequestEnvelope(
            intent=f"domain:{domain_id}",
            user_query=objective,
            user_id=user_id,
            tenant_id=tenant_id,
            slots={
                "domain_id": domain_id,
                "required_artifact_types": required,
            },
        )
        effective_run_id, _, _ = self.run_store.create_run(
            request,
            request.intent or f"domain:{domain_id}",
            run_id=run_id,
            reuse_existing=run_id in self._prepared_run_ids,
        )
        self._prepared_run_ids.discard(effective_run_id)
        graph = self.planner.build_lazy_graph(
            domain_plan(
                manifest,
                domain_id,
                objective,
                request,
                input_artifacts,
                required,
                preferred_capabilities,
            )
        )
        if (
            graph.governance.timeout_seconds is None
            and str(graph.metadata.get("deadline_policy") or "default") != "unbounded"
        ):
            graph.governance.timeout_seconds = float(self.settings.run_timeout_seconds)
        thread_id = str(
            request.thread_id or request.slots.get("chat_thread_id") or graph.graph_id
        )
        decision = domain_intake(domain_id, request)
        outcome = self.turn_runner.execute_task(
            request=request,
            decision=decision,
            run_id=effective_run_id,
            thread_id=thread_id,
            execution_mode="graph",
            graph=graph,
            seed_artifacts=input_artifacts,
            event_callback=event_callback,
        )
        result = cast(ExecutionRunResult, outcome.result)
        self.turn_runner.finalize(
            outcome=outcome,
            response_factory=lambda value: self._response_from_graph(request, value),
        )
        return result

    def run_request(
        self,
        request: RequestEnvelope,
        *,
        run_id: str | None = None,
        intake_decision: RequestIntakeDecision | None = None,
        event_callback: EventCallback | None = None,
        turn_id: str | None = None,
    ) -> ExecutionRunResult:
        """Compatibility facade that still enters the canonical TurnRunner."""
        decision = intake_decision or self.request_intake_decision(request)
        if decision.status != "accepted":
            raise ValueError(
                "Agent OS RequestIntake requires clarification before execution"
            )
        resolved_request = decision.apply_to(request)
        effective_run_id, _, _ = self.run_store.create_run(
            resolved_request,
            resolved_request.intent or "domain_task",
            run_id=run_id,
            reuse_existing=bool(run_id and run_id in self._prepared_run_ids),
        )
        with self._lock:
            self._prepared_run_ids.add(effective_run_id)
        thread_id = str(
            resolved_request.thread_id
            or resolved_request.slots.get("chat_thread_id")
            or f"thread_{effective_run_id}"
        )
        outcome = self.turn_runner.execute_task(
            request=resolved_request,
            decision=decision,
            run_id=effective_run_id,
            thread_id=thread_id,
            execution_mode="graph",
            turn_config=self._domain_turn_config(
                request=resolved_request,
                decision=decision,
                execution_mode="graph",
            ),
            event_callback=event_callback,
        )
        self._prepared_run_ids.discard(effective_run_id)
        self.turn_runner.finalize(
            outcome=outcome,
            response_factory=lambda value: self._response_from_graph(
                resolved_request, value
            ),
        )
        return cast(ExecutionRunResult, outcome.result)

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
    ) -> GraphStepOutcome | ExecutionRunResult:
        """Advance one Graph safe point under the enclosing Root Turn."""
        if not step:
            raise ValueError(
                "GraphRunner must be advanced through the TurnRunner safe-point adapter"
            )
        if resume:
            self._validate_continuation_request(request)
        runner = self._runner(
            run_id,
            event_callback=event_callback,
            turn_id=turn_id,
            deadline_at=deadline_at,
        )
        with self._lock:
            self._active[run_id] = runner
        try:
            if resume:
                persisted = parse_required_record(read_json(runner.snapshot_path), lambda: ValueError(f"graph snapshot is missing: {run_id}"))
                snapshot = ExecutionRunSnapshot.model_validate(persisted)
                step_outcome = runner.step(
                    graph=snapshot.graph,
                    run_id=snapshot.run_id,
                    thread_id=snapshot.thread_id,
                    request_id=snapshot.request_id,
                    user_id=snapshot.user_id,
                    tenant_id=snapshot.tenant_id,
                    resume=True,
                )
            else:
                if graph is None:
                    raise ValueError("Graph execution requires a graph")
                step_outcome = runner.step(
                    graph=graph,
                    run_id=run_id,
                    thread_id=thread_id,
                    request_id=request.request_id,
                    user_id=request.user_id,
                    tenant_id=request.tenant_id,
                    seed_artifacts=list(seed_artifacts) if seed_artifacts else [],
                )
            result = step_outcome.result
            if result.snapshot.status in _DELIVERY_STATUSES:
                result = self._ensure_graph_assistant_message(
                    result,
                    deadline_at=deadline_at,
                )
            self._update_graph_agent_state(result)
            if result.snapshot.status in _DELIVERY_STATUSES:
                self._write_summary(result, intent=intent or request.intent)
            return step_outcome.model_copy(update={"result": result})
        finally:
            with self._lock:
                self._active.pop(run_id, None)

    def _execute_prebuilt_graph(
        self, context: TurnContext
    ) -> GraphStepOutcome | ExecutionRunResult:
        """Execute a caller-supplied graph inside the canonical Turn lifecycle."""
        graph = context.graph
        if graph is None:
            raise ValueError("prebuilt Graph execution requires a graph")
        paths = self.run_store.load_run_paths(context.run_id)
        self._write_graph_agent_state(
            paths.root,
            run_id=context.run_id,
            request=context.request,
            thread_id=context.thread_id,
            graph=graph,
            status="running",
        )
        write_json(
            paths.root / "agent_os_request.json",
            {
                "run_id": context.run_id,
                "thread_id": context.thread_id,
                "request": compact_persisted_request(context.request),
                "request_intake": context.decision.model_dump(mode="json"),
                **graph_request_fields(graph, context.request.intent),
            },
        )
        return self._run_graph_runner(
            run_id=context.run_id,
            request=context.request,
            thread_id=context.thread_id,
            graph=graph,
            seed_artifacts=context.seed_artifacts,
            event_callback=context.event_callback,
            turn_id=context.turn.turn_id,
            intent=context.request.intent,
            deadline_at=context.deadline_at,
            step=True,
        )

    def _execute_graph_task(
        self,
        request: RequestEnvelope,
        *,
        run_id: str | None = None,
        intake_decision: RequestIntakeDecision | None = None,
        event_callback: EventCallback | None = None,
        turn_id: str | None = None,
        step: bool = False,
        deadline_at: float | None = None,
    ) -> GraphStepOutcome | ExecutionRunResult:
        decision = intake_decision or self.request_intake_decision(request)
        if decision.status != "accepted":
            raise ValueError(
                "Agent OS RequestIntake requires clarification before execution"
            )
        # ``_handle_routed_request`` has already applied the intake decision and
        # then run the DB-backed report preflight.  Applying the decision a
        # second time here would let its earlier, caller-supplied slots replace
        # the trusted Bundle snapshots frozen by that preflight.
        if not str(request.intent or "").strip():
            request = decision.apply_to(request)
        intent = str(request.intent or "").strip()
        input_payload = parse_graph_input(request)
        graph = self._build_initial_graph(request=request, decision=decision)
        effective_run_id, paths, _ = self.run_store.create_run(
            request,
            intent,
            run_id=run_id,
            reuse_existing=run_id in self._prepared_run_ids,
        )
        self._prepared_run_ids.discard(effective_run_id)
        thread_id = str(
            request.thread_id or request.slots.get("chat_thread_id") or graph.graph_id
        )
        self._write_graph_agent_state(
            paths.root,
            run_id=effective_run_id,
            request=request,
            thread_id=thread_id,
            graph=graph,
            status="running",
        )
        add_request_fields(request, input_payload)
        write_json(
            paths.root / "agent_os_request.json",
            {
                "run_id": effective_run_id,
                "thread_id": thread_id,
                "request": compact_persisted_request(request),
                **intake_record(decision),
                **graph_request_fields(graph, intent),
            },
        )
        return self._run_graph_runner(
            run_id=effective_run_id,
            request=request,
            thread_id=thread_id,
            graph=graph,
            seed_artifacts=[
                ArtifactDraft(
                    artifact_type="user_request",
                    content=input_payload,
                    source_refs=[{"type": "request", "id": request.request_id}],
                )
            ],
            event_callback=event_callback,
            turn_id=turn_id,
            intent=intent,
            deadline_at=deadline_at,
            step=step,
        )

    def handle_request(
        self,
        request: RequestEnvelope,
        *,
        run_id: str | None = None,
        event_callback: EventCallback | None = None,
    ) -> ResponseEnvelope:
        """Run one request through the single Main Agent entry protocol."""
        request = self._merge_pending_clarification(request, run_id=run_id)
        existing_run_id = self.run_store.find_run_by_idempotency_key(
            request.idempotency_key or "",
            tenant_id=request.tenant_id,
            user_id=request.user_id,
        )
        if existing_run_id:
            persisted_response = read_json(
                self.run_store.load_run_paths(existing_run_id).root / "response.json"
            )
            if isinstance(persisted_response, dict):
                response = ResponseEnvelope.model_validate(persisted_response)
                self.turn_runner.reconcile_persisted_response(response)
                return response
            # The owning background worker must enter its reservation once;
            # it is not a duplicate of itself. External repeats (including a
            # different request ID) still only observe the existing lifecycle.
            if not self._claim_prepared_start(request, run_id, existing_run_id):
                return self._inflight_idempotent_response(existing_run_id)
        reuse_existing = False
        if run_id:
            existing_paths = self.run_store.load_run_paths(run_id)
            reuse_existing = (
                run_id in self._prepared_run_ids
                or isinstance(
                    read_json(existing_paths.root / "agent_os_pending.json"), dict
                )
                or isinstance(
                    read_json(existing_paths.root / "clarification_pending.json"), dict
                )
            )
        thread_id = str(request.thread_id or f"thread_{run_id or generate_ulid()}")
        routed_request = request.model_copy(update={"thread_id": thread_id})
        effective_run_id, _, _ = self.run_store.create_run(
            routed_request,
            request.intent or "agent_os.pending",
            run_id=run_id,
            reuse_existing=reuse_existing,
        )
        with self._lock:
            self._prepared_run_ids.add(effective_run_id)
        try:
            return self._handle_routed_request(
                routed_request=routed_request,
                effective_run_id=effective_run_id,
                thread_id=thread_id,
                run_id=run_id,
                event_callback=event_callback,
            )
        finally:
            with self._lock:
                self._prepared_run_ids.discard(effective_run_id)
                self._starting_prepared_run_ids.discard(effective_run_id)

    def _claim_prepared_start(
        self, request: RequestEnvelope, run_id: str | None, existing_run_id: str
    ) -> bool:
        """Claim only this process's original, unstarted reservation.

        The API worker lease owns cross-process exclusion. The in-memory claim
        also prevents concurrent entries before the first Turn is persisted.
        Restart recovery must explicitly adopt the reservation first.
        """
        if run_id != existing_run_id:
            return False
        with self._lock:
            if (
                run_id not in self._prepared_run_ids
                or run_id in self._starting_prepared_run_ids
            ):
                return False
            root = self.run_store.load_run_paths(run_id).root
            pending = read_json(root / "agent_os_pending.json")
            if (
                not isinstance(pending, dict)
                or pending.get("request_id") != request.request_id
            ):
                return False
            if any(
                (root / name).exists()
                for name in (
                    "turn_state.json",
                    "main_agent_state.json",
                    "execution_snapshot.json",
                    "response.json",
                )
            ):
                return False
            self._starting_prepared_run_ids.add(run_id)
            return True

    def _inflight_idempotent_response(self, run_id: str) -> ResponseEnvelope:
        """Return a stable response while an idempotent Run has no result yet."""
        root = self.run_store.load_run_paths(run_id).root
        request_payload = read_run_fields(root / "request.json")
        request = RequestEnvelope.model_validate(request_payload)
        turn = read_json(root / "turn_state.json")
        if not isinstance(turn, dict):
            turn = {}
        raw_status = str(turn.get("status") or "received")
        status = (
            raw_status
            if raw_status
            in {
                "running",
                "paused",
                "waiting_approval",
                "gated",
                "completed",
                "completed_partial",
                "failed",
                "cancelled",
                "timed_out",
            }
            else "running"
        )
        task = read_json(root / "task_state.json")
        continuation = task.get("continuation") if isinstance(task, dict) else None
        return ResponseEnvelope(
            request_id=request.request_id,
            run_id=run_id,
            thread_id=str(turn.get("thread_id") or request.thread_id or "") or None,
            turn_id=str(turn.get("turn_id") or "") or None,
            task_type=str(turn.get("task_type") or "regular"),
            mode=(
                cast(TurnExecutionMode, str(turn.get("execution_mode")))
                if turn.get("execution_mode") in {"core", "task", "graph"}
                else None
            ),
            status=cast(ResponseStatus, status),
            message=(
                "该幂等 Run 已在执行中。"
                if status == "running"
                else runtime_status_message(status, subject="Agent OS Run ")
            ),
            progress=ProgressState(
                current_phase="turn",
                active_agent="main_agent",
                latest_event="turn_replayed_for_idempotency",
                status_message=runtime_status_message(status, subject="Agent OS Run "),
                percent=100 if status in RUN_TERMINAL_STATUSES else 0,
            ),
            continuation=continuation if isinstance(continuation, dict) else None,
            child_turn_ids=parse_turn_children(turn),
        )

    def _handle_routed_request(
        self,
        *,
        routed_request: RequestEnvelope,
        effective_run_id: str,
        thread_id: str,
        run_id: str | None,
        event_callback: EventCallback | None = None,
    ) -> ResponseEnvelope:
        decision = self.main_agent.route(
            request=routed_request,
            run_id=effective_run_id,
            thread_id=thread_id,
            intake_resolver=self.request_intake.resolve,
            runtime_context={"recent_runs": self.run_store.list_runs()},
            event_callback=event_callback,
        )
        if decision.status == "needs_clarification":
            return self._request_clarification(
                routed_request, decision, run_id, effective_run_id, event_callback
            )

        resolved_request = decision.apply_to(routed_request)
        if callable(self._resolved_request_preflight):
            resolved_request = self._resolved_request_preflight(resolved_request)
        if run_id and self._is_pending_clarification(run_id):
            self._complete_clarification_run(
                run_id=run_id,
                request=resolved_request,
                event_callback=event_callback,
            )
            with self._lock:
                self._prepared_run_ids.add(effective_run_id)
        execution_mode = (
            "graph"
            if decision.request_kind == "domain_task"
            else decision.recommended_mode
        )
        if execution_mode == "graph":
            response_factory = lambda result: self._response_from_graph(
                resolved_request, result
            )
        else:
            response_factory = lambda result: self._finalize_core_turn_response(
                resolved_request, result
            )
        turn_config = (
            self._domain_turn_config(
                request=resolved_request,
                decision=decision,
                execution_mode=execution_mode,
            )
            if execution_mode == "graph"
            else None
        )
        if execution_mode != "graph":
            paths = self.run_store.load_run_paths(effective_run_id)
            self._prepared_run_ids.discard(effective_run_id)
            resolved_request = write_core_request(
                paths.root,
                resolved_request,
                effective_run_id,
                thread_id,
                execution_mode,
                decision,
            )
        return self.turn_runner.run(
            request=resolved_request,
            decision=decision,
            run_id=effective_run_id,
            thread_id=thread_id,
            execution_mode=execution_mode,
            turn_config=turn_config,
            response_factory=response_factory,
            event_callback=event_callback,
        )

    def _domain_turn_config(
        self,
        *,
        request: RequestEnvelope,
        decision: RequestIntakeDecision,
        execution_mode: str,
    ) -> TurnConfig:
        """Align the root Turn deadline policy with the selected DomainPack profile.

        UZI research profiles describe depth and expected latency; upstream
        waits for submitted fetchers instead of enforcing a wall-clock cutoff.
        The enclosing root Turn must therefore opt out of the Agent OS default
        deadline whenever the selected profile declares unbounded execution.
        """

        config = self.turn_runner.resolve_config(
            request=request,
            decision=decision,
            execution_mode=cast(TurnExecutionMode, execution_mode),
        )
        explicit_turn_config = request.constraints.get("turn_config")
        if isinstance(explicit_turn_config, TurnConfig):
            if {
                "deadline_policy",
                "timeout_seconds",
            } & explicit_turn_config.model_fields_set:
                return config
        elif (
            isinstance(explicit_turn_config, dict)
            and {"deadline_policy", "timeout_seconds"} & explicit_turn_config.keys()
        ):
            return config

        domain_id = str(decision.domain_id or "").strip()
        if not domain_id:
            return config
        manifest = self.registry.get(domain_id)
        policies = manifest.planner_policies
        profiles = dict(policies.get("research_profiles") or {})
        explicit_profile = (
            str(
                request.constraints.get("research_profile")
                or request.slots.get("research_profile")
                or ""
            )
            .strip()
            .lower()
        )
        intent = str(request.intent or decision.intent or "").strip()
        selected_profile = (
            explicit_profile
            if explicit_profile in profiles
            else str((policies.get("intent_profiles") or {}).get(intent) or "")
            .strip()
            .lower()
            or str(policies.get("default_profile") or "").strip().lower()
        )
        profile_policy = dict(profiles.get(selected_profile) or {})
        deadline_policy = (
            str(profile_policy.get("deadline_policy") or "default").strip().lower()
        )
        if deadline_policy not in {"default", "unbounded"}:
            raise ValueError(
                f"unsupported research profile deadline policy: {deadline_policy}"
            )
        if deadline_policy == "unbounded":
            return config.model_copy(
                update={"deadline_policy": "unbounded", "timeout_seconds": None}
            )
        timeout = profile_policy.get("max_duration_seconds")
        if timeout is None:
            return config
        return config.model_copy(update={"timeout_seconds": float(timeout)})

    def request_intake_decision(
        self, request: RequestEnvelope
    ) -> RequestIntakeDecision:
        return self.request_intake.resolve(
            request,
            runtime_context={"recent_runs": self.run_store.list_runs()},
        )

    def _build_initial_graph(
        self,
        *,
        request: RequestEnvelope,
        decision: RequestIntakeDecision,
    ) -> ExecutionGraph:
        """Build a lazy graph from the accepted request and installed Pack contracts."""
        domain_id = str(
            decision.domain_id or request.slots.get("domain_id") or ""
        ).strip()
        if not domain_id:
            raise ValueError("accepted domain request has no DomainPack")
        manifest = self.registry.get(domain_id)

        build: Callable[[CapabilityPlanningRequest], ExecutionGraph] = (
            self.plan_agent.build_initial_graph
        )
        return build(initial_plan(request, decision, domain_id, manifest))

    def patch(
        self,
        run_id: str,
        patch: ExecutionGraphPatch,
        *,
        actor: str | None = None,
    ) -> bool:
        if actor != "main_agent.plan_agent" or patch.actor != actor:
            raise PermissionError(
                "only the Main Agent PlanAgent role may submit an Agent OS graph patch"
            )
        with self._lock:
            runner = self._active.get(run_id)
        if runner is None:
            runner = self._runner(run_id)
            snapshot = read_json(runner.snapshot_path)
            if (
                not isinstance(snapshot, dict)
                or str(snapshot.get("status") or "") in RUN_TERMINAL_STATUSES
            ):
                return False
        runner.submit_patch(patch)
        return True

    def _runner(
        self,
        run_id: str,
        *,
        event_callback: EventCallback | None = None,
        turn_id: str | None = None,
        deadline_at: float | None = None,
    ) -> ExecutionGraphRunner:
        paths = self.run_store.load_run_paths(run_id)
        request_payload = read_json(paths.request)
        if isinstance(request_payload, dict) and isinstance(
            request_payload.get("request"), dict
        ):
            request_payload = request_payload["request"]
        fields = request_payload if isinstance(request_payload, dict) else {}
        constraints = fields.get("constraints")
        frozen_report = isinstance(constraints, dict) and (
            constraints.get("data_source_mode") == "bundle_only"
            or bool(constraints.get("report_manifest_id"))
        )
        # Frozen reports already emit structured runtime/UZI progress. Avoid
        # extra synchronous model calls for node and tool progress prose only.
        return ExecutionGraphRunner(
            registry=self.registry,
            run_root=paths.root,
            dynamic_planner=self.plan_agent,
            memory_store=self.memory,
            tool_registry=self.main_agent.tools,
            skill_runtime_factory=lambda domain_id, version: PackSkillRuntime(
                registry=self.registry,
                settings=self.settings,
                domain_id=domain_id,
                version=version,
            ),
            settings=self.settings,
            llm_provider=self.provider,
            cache_root=self.settings.memory_root / "agent_os_cache",
            event_callback=event_callback,
            progress_observer=None
            if frozen_report
            else self.main_agent.observe_graph_progress,
            turn_id=turn_id,
            user_id=fields.get("user_id"),
            tenant_id=fields.get("tenant_id"),
            deadline_at=deadline_at,
        )

    def _runner_board(self, run_id: str) -> ArtifactBoard:
        return self._runner(run_id).board

    def _ensure_graph_assistant_message(
        self,
        result: ExecutionRunResult,
        *,
        deadline_at: float | None = None,
    ) -> ExecutionRunResult:
        from research_system.runtime.graph_delivery import (
            ensure_graph_assistant_message,
        )

        return ensure_graph_assistant_message(
            self,
            result,
            deadline_at=deadline_at,
        )


__all__ = ["AgentOS"]
