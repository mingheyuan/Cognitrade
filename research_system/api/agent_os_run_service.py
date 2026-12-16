from __future__ import annotations

from abc import ABC, abstractmethod
from collections.abc import Callable, Iterable, Mapping
from concurrent.futures import ThreadPoolExecutor
from threading import RLock
from typing import Any, Protocol, TypedDict, cast

from research_system.api.run_access import BatchViews
from research_system.api.run_background import (
    BackgroundRuns,
    ChatCompletion,
    parse_failed_request_id,
    parse_pending_owner,
    parse_pending_request,
)
from research_system.api.run_diagnostics import RunDiagnostics
from research_system.api.run_history import RunHistory
from research_system.market_data import ReportInputService
from research_system.runtime import (
    AgentOS,
    Settings,
    generate_ulid,
    read_json,
    record_runtime_failure,
    runtime_status_message,
)
from research_system.schemas import (
    ExecutionRunResult,
    MainAgentState,
    ProgressState,
    RequestEnvelope,
    ResponseEnvelope,
)


class HoldingBatchRecovery(ABC):
    """Resume pending fund reports only once the preflight service is ready."""

    @abstractmethod
    def recover_pending_batches(self) -> None: ...


class _ReportFreezer(Protocol):
    def freeze_request(self, request: RequestEnvelope) -> RequestEnvelope: ...


_RESUMABLE_STATUSES = frozenset({
    "running", "paused", "waiting_approval", "gated", "timed_out", "failed", "cancelled",
})


class _CoreResumeResult(Protocol):
    status: str
    message: str
    artifact_ids: list[str]


class _ResumableBatch(TypedDict):
    status: str
    holdings: list[Mapping[str, object]]


class AgentOSRunService(RunHistory, RunDiagnostics, BackgroundRuns):
    """Versioned API adapter backed exclusively by canonical Agent OS state."""

    identity_scoped = True

    def __init__(self, agent_os: AgentOS) -> None:
        self.agent_os = agent_os
        # Embedded runtimes can omit either of the two scheduling limits.
        settings = agent_os.settings
        workers = settings.max_child_threads_per_turn if type(settings) is Settings else getattr(
            settings, "max_child_threads_per_turn", 4,
        )
        self._background_executor = ThreadPoolExecutor(max_workers=max(1, int(workers)))
        self._background_futures = {}
        self._background_lock = RLock()
        super().__init__()
        self._worker_id = f"api-worker:{generate_ulid()}"
        self._chat_completion_callback: ChatCompletion | None = None
        self._fund_holding_reports: BatchViews | None = None
        self._report_inputs: _ReportFreezer | None = None
        self._deferred_report_recovery = False
        settings = agent_os.settings
        timeout = settings.run_timeout_seconds if type(settings) is Settings else getattr(
            settings, "run_timeout_seconds", 300.0,
        )
        self._lease_seconds = max(float(timeout) * 2.0, 60.0)
        self._recover_pending_runs()

    def bind_chat_completion(self, callback: ChatCompletion | None) -> None:
        """Bind an optional transport callback for completed background runs."""
        self._chat_completion_callback = callback

    def bind_fund_holding_reports(self, service: BatchViews | None) -> None:
        """Bind the Pack-specific batch facade without changing Agent OS execution."""
        self._fund_holding_reports = service

    def bind_report_inputs(self, service: _ReportFreezer) -> None:
        """Bind the DB-backed formal-report Bundle preflight boundary."""
        self._report_inputs = service
        if type(self.agent_os) is AgentOS:
            self.agent_os.bind_resolved_request_preflight(service.freeze_request)
        elif callable(binder := getattr(self.agent_os, "bind_resolved_request_preflight", None)):
            binder(service.freeze_request)
        # Plugins may expose only initial admission or only continuation.
        # Resolve both continuation hooks before deciding whether to bind.
        continuation: Callable[[Callable[[RequestEnvelope], None]], None] | None
        validator: Callable[[RequestEnvelope], None] | None
        if type(self.agent_os) is AgentOS:
            continuation = self.agent_os.bind_continuation_preflight
        else:
            bind = getattr(self.agent_os, "bind_continuation_preflight", None)
            continuation = bind if callable(bind) else None
        if type(service) is ReportInputService:
            validator = service.validate_continuation_request
        else:
            validate = getattr(service, "validate_continuation_request", None)
            validator = validate if callable(validate) else None
        if continuation is not None and validator is not None:
            continuation(validator)
        if self._deferred_report_recovery:
            self._deferred_report_recovery = False
            self._recover_pending_runs()
        # Resolve after single-run recovery because an embedded host may bind
        # its batch coordinator while those runs are being adopted.
        reports = self._fund_holding_reports
        if isinstance(reports, HoldingBatchRecovery):
            reports.recover_pending_batches()
        elif reports is not None and callable(recover := getattr(reports, "recover_pending_batches", None)):
            recover()

    @property
    def report_input_service(self) -> _ReportFreezer | None:
        return self._report_inputs

    def run(self, request: RequestEnvelope, *, run_id: str | None = None) -> ResponseEnvelope:
        if bool(request.constraints.get("background")):
            return self.submit_background(request)
        request = self._freeze_report_inputs(request)
        return self.agent_os.handle_request(request, run_id=run_id)

    def submit_background(self, request: RequestEnvelope) -> ResponseEnvelope:
        request = self._prepare_background_report_inputs(request)
        # Reserve once before starting a worker. Otherwise concurrent repeated
        # POSTs create orphan reservations even if execution later deduplicates.
        with self._background_lock:
            existing_run_id = self.agent_os.run_store.find_run_by_idempotency_key(
                request.idempotency_key or "",
                tenant_id=request.tenant_id,
                user_id=request.user_id,
            )
            if existing_run_id:
                return self.agent_os.handle_request(request)
            run_id = generate_ulid()
            self.agent_os.prepare_run(
                request,
                run_id=run_id,
                intent=request.intent or "agent_os.pending",
            )
            self._submit_background_worker(run_id, request)
        return ResponseEnvelope(
            request_id=request.request_id,
            run_id=run_id,
            mode="core",
            intent=request.intent,
            status="running",
            message="Agent OS 已接受请求并启动后台运行。",
            progress=ProgressState(
                current_phase="request_intake",
                active_agent="main_agent",
                latest_event="run_accepted",
                status_message="Agent OS 已接受运行，请通过执行事件查看进度。",
                percent=0,
            ),
            result={
                "protocol": "agent_os",
                "mode": "pending",
                "background": True,
            },
        )

    def _prepare_background_report_inputs(self, request: RequestEnvelope) -> RequestEnvelope:
        service = self._report_inputs
        if service is None:
            return request
        if type(service) is ReportInputService:
            if service.validate_pinned_manifest_reference(request):
                return request
        else:
            # A freeze-only extension need not support compact pinned references.
            validator = getattr(service, "validate_pinned_manifest_reference", None)
            if callable(validator) and validator(request):
                return request
        return service.freeze_request(request)

    def _freeze_report_inputs(self, request: RequestEnvelope) -> RequestEnvelope:
        service = self._report_inputs
        if service is None:
            return request
        return service.freeze_request(request)

    def _recover_pending_runs(self) -> None:
        runs_root = self.agent_os.settings.runs_root
        if not runs_root.exists():
            return
        for run_root in sorted(runs_root.iterdir()):
            if not run_root.is_dir() or read_json(run_root / "response.json") is not None:
                continue
            if read_json(run_root / "agent_os_pending.json") is None:
                continue
            owner = parse_pending_owner(read_json(run_root / "request.json"))
            if owner == "holdings":
                continue
            if self._report_inputs is None and owner == "report":
                # API construction precedes binding of the report preflight.
                self._deferred_report_recovery = True
                continue
            request_payload: object = None
            try:
                request_payload = read_json(run_root / "request.json")
                request = parse_pending_request(request_payload)
                self.agent_os.adopt_prepared_run(run_root.name)
                self._submit_background_worker(run_root.name, request)
            except Exception as exc:  # noqa: BLE001 - Recovery of one pending run must not stop the scan.
                record_runtime_failure("runs.recover", exc)
                self._mark_background_failed(
                    run_root.name,
                    request_id=parse_failed_request_id(request_payload),
                    error="后台运行预留记录无法恢复",
                )

    def detail(
        self,
        run_id: str,
        *,
        user_id: str | None = None,
        tenant_id: str | None = None,
    ) -> dict[str, Any]:
        self._assert_run_scope(run_id, user_id=user_id, tenant_id=tenant_id)
        holding_reports = self._fund_holding_reports
        if holding_reports is not None and holding_reports.is_batch(run_id):
            return holding_reports.run_detail(
                run_id,
                user_id=user_id,
                tenant_id=tenant_id,
            )
        self._require_fund_child_lineage(
            run_id,
            user_id=user_id,
            tenant_id=tenant_id,
        )
        return self.agent_os.inspect_run(run_id)

    def report_artifacts(
        self,
        run_id: str,
        *,
        user_id: str | None = None,
        tenant_id: str | None = None,
    ) -> list[dict[str, Any]]:
        self._assert_run_scope(run_id, user_id=user_id, tenant_id=tenant_id)
        holding_reports = self._fund_holding_reports
        if holding_reports is not None and holding_reports.is_batch(run_id):
            payload = holding_reports.artifacts(
                run_id,
                status="active",
                user_id=user_id,
                tenant_id=tenant_id,
            )
            return list(cast(Iterable[dict[str, object]], payload.get("artifacts") or []))
        self._require_fund_child_lineage(
            run_id,
            user_id=user_id,
            tenant_id=tenant_id,
        )
        return self.agent_os.report_artifacts(run_id)

    def artifacts(
        self,
        run_id: str,
        *,
        artifact_type: str | None = None,
        status: str | None = "active",
        include_heavy_content: bool = False,
        user_id: str | None = None,
        tenant_id: str | None = None,
    ) -> dict[str, Any]:
        self._assert_run_scope(run_id, user_id=user_id, tenant_id=tenant_id)
        holding_reports = self._fund_holding_reports
        if holding_reports is not None and holding_reports.is_batch(run_id):
            return holding_reports.artifacts(
                run_id,
                artifact_type=artifact_type,
                status=status,
                user_id=user_id,
                tenant_id=tenant_id,
            )
        self._require_fund_child_lineage(
            run_id,
            user_id=user_id,
            tenant_id=tenant_id,
        )
        detail = self.agent_os.inspect_run(
            run_id,
            omit_heavy_content=not (bool(artifact_type) or include_heavy_content),
        )
        artifacts = list(detail.get("artifacts") or [])
        if artifact_type:
            artifacts = [
                artifact
                for artifact in artifacts
                if str(artifact.get("artifact_type") or "") == artifact_type
            ]
        if status:
            artifacts = [
                artifact
                for artifact in artifacts
                if str(artifact.get("status") or "") == status
            ]
        return {
            "run_id": run_id,
            "mode": detail.get("mode", "graph"),
            "status": (detail.get("turn") or {}).get("status")
            or (detail.get("snapshot") or {}).get("status"),
            "turn": detail.get("turn"),
            "artifacts": artifacts,
        }

    def thread(
        self,
        run_id: str,
        thread_id: str,
        *,
        user_id: str | None = None,
        tenant_id: str | None = None,
    ) -> dict[str, Any]:
        self._assert_run_scope(run_id, user_id=user_id, tenant_id=tenant_id)
        holding_reports = self._fund_holding_reports
        if holding_reports is not None and holding_reports.is_batch(run_id):
            batch = holding_reports.detail(run_id, user_id=user_id, tenant_id=tenant_id)
            return {
                "run_id": run_id,
                "thread_id": thread_id,
                "mode": "fund_holding_batch",
                "scope": "fund_holding_batch",
                "scope_thread_ids": [thread_id],
                "snapshot": batch,
            }
        self._require_fund_child_lineage(
            run_id,
            user_id=user_id,
            tenant_id=tenant_id,
        )
        detail = self.agent_os.inspect_run(run_id)
        if detail.get("mode") == "pending":
            request = detail.get("request") or {}
            expected_thread = request.get("thread_id") or (request.get("slots") or {}).get("chat_thread_id")
            if expected_thread and thread_id != expected_thread:
                raise KeyError(f"thread not found: {thread_id}")
            return {
                "run_id": run_id,
                "thread_id": expected_thread or thread_id,
                "scope": "background_pending",
                "scope_thread_ids": [expected_thread or thread_id],
                "snapshot": detail.get("snapshot"),
                "artifacts": [],
                "events": self._execution_events(run_id),
            }
        if detail.get("mode") == "core":
            state = MainAgentState.model_validate(detail["snapshot"])
            turn = detail.get("turn") or {}
            if thread_id != state.thread_id:
                raise KeyError(f"thread not found: {thread_id}")
            return {
                "run_id": run_id,
                "thread_id": thread_id,
                "scope": "core_agent_loop",
                "scope_thread_ids": [thread_id],
                "snapshot": state.model_dump(mode="json"),
                "turn": turn,
                "artifacts": detail.get("artifacts") or [],
                "events": self._execution_events(run_id),
            }
        snapshot = self._snapshot(run_id)
        if thread_id != snapshot.thread_id:
            raise KeyError(f"thread not found: {thread_id}")
        return self._thread_payload(run_id, snapshot)

    def thread_replay(
        self,
        run_id: str,
        thread_id: str,
        *,
        user_id: str | None = None,
        tenant_id: str | None = None,
    ) -> dict[str, Any]:
        return self.thread(
            run_id,
            thread_id,
            user_id=user_id,
            tenant_id=tenant_id,
        )

    def resume(
        self,
        run_id: str,
        *,
        user_id: str | None = None,
        tenant_id: str | None = None,
    ) -> dict[str, Any]:
        self._assert_run_scope(run_id, user_id=user_id, tenant_id=tenant_id)
        holding_reports = self._fund_holding_reports
        if holding_reports is not None and holding_reports.is_batch(run_id):
            batch = cast(_ResumableBatch, holding_reports.detail(run_id, user_id=user_id, tenant_id=tenant_id))
            return {
                "run_id": run_id,
                "mode": "fund_holding_batch",
                "status": batch["status"],
                "resumable": any(item["status"] in {"failed", "cancelled"} for item in batch["holdings"]),
                "resume_from": {
                    "child_run_ids": [
                        item.get("child_run_id")
                        for item in batch["holdings"]
                        if item["status"] in {"failed", "cancelled"}
                    ]
                },
            }
        self._require_fund_child_lineage(
            run_id,
            user_id=user_id,
            tenant_id=tenant_id,
        )
        detail = self.agent_os.inspect_run(run_id)
        if detail.get("mode") == "pending":
            return {
                "run_id": run_id,
                "mode": "pending",
                "status": (detail.get("snapshot") or {}).get("status", "received"),
                "resumable": True,
                "resume_from": None,
            }
        if detail.get("mode") == "core":
            return self._resume_core(run_id, detail)
        snapshot = self._snapshot(run_id)
        return {
            "run_id": run_id,
            "status": snapshot.status,
            "resumable": snapshot.status in _RESUMABLE_STATUSES,
            "resume_from": {
                "graph_revision": snapshot.graph.revision,
                "pending_nodes": [
                    node_id
                    for node_id, state in snapshot.node_states.items()
                    if state.status in {"pending", "waiting", "running"}
                ],
            },
        }

    def _resume_core(self, run_id: str, detail: Mapping[str, Any]) -> dict[str, object]:
        state = MainAgentState.model_validate(detail["snapshot"])
        turn_status = str((detail.get("turn") or {}).get("status") or "")
        if state.status == "paused" or turn_status in _RESUMABLE_STATUSES:
            # The core branch returns a MainAgentRunResult, unlike graph runs.
            result = cast(_CoreResumeResult, self.agent_os.resume(run_id))
            return {
                "run_id": run_id,
                "mode": "core",
                "status": result.status,
                "resumable": False,
                "resume_from": None,
                "message": result.message,
                "artifact_ids": list(result.artifact_ids),
            }
        return {
            "run_id": run_id,
            "mode": "core",
            "status": state.status,
            "resumable": False,
            "resume_from": None,
        }

    def cancel(
        self,
        run_id: str,
        *,
        user_id: str | None = None,
        tenant_id: str | None = None,
    ) -> dict[str, Any]:
        self._assert_run_scope(run_id, user_id=user_id, tenant_id=tenant_id)
        holding_reports = self._fund_holding_reports
        if holding_reports is not None and holding_reports.is_batch(run_id):
            batch = holding_reports.cancel(run_id, user_id=user_id, tenant_id=tenant_id)
            return {
                "run_id": run_id,
                "mode": "fund_holding_batch",
                "status": batch["status"],
                "message": "已请求取消运行",
                "cancellation_requested": True,
            }
        cancelled = self.agent_os.cancel(run_id)
        detail = self.agent_os.inspect_run(run_id, include_artifacts=False)
        if detail.get("mode") == "core":
            state = MainAgentState.model_validate(detail["snapshot"])
            return {
                "run_id": run_id,
                "mode": "core",
                "status": state.status,
                "message": "已请求取消运行" if cancelled else "运行当前不处于活动状态",
                "cancellation_requested": cancelled,
            }
        snapshot = self._snapshot(run_id)
        return {
            "run_id": run_id,
            "status": snapshot.status,
            "message": "已请求取消运行" if cancelled else "运行当前不处于活动状态",
            "cancellation_requested": cancelled,
        }

    def pause(
        self,
        run_id: str,
        *,
        user_id: str | None = None,
        tenant_id: str | None = None,
    ) -> dict[str, Any]:
        self._assert_run_scope(run_id, user_id=user_id, tenant_id=tenant_id)
        paused = self.agent_os.pause(run_id)
        detail = self.agent_os.inspect_run(run_id, include_artifacts=False)
        turn = detail.get("turn") or {}
        return {
            "run_id": run_id,
            "status": turn.get("status") or (detail.get("snapshot") or {}).get("status"),
            "message": "已请求暂停运行" if paused else "运行当前不处于活动状态",
            "pause_requested": paused,
        }

    def rerun_from(
        self,
        run_id: str,
        *,
        from_node: str,
        user_id: str | None = None,
        tenant_id: str | None = None,
    ) -> ResponseEnvelope:
        self._assert_run_scope(run_id, user_id=user_id, tenant_id=tenant_id)
        self._require_fund_child_lineage(
            run_id,
            user_id=user_id,
            tenant_id=tenant_id,
        )
        request = self._request_envelope(run_id)
        return self._response(request, self.agent_os.rerun_from(run_id, from_node))

    def _response(
        self,
        request: RequestEnvelope,
        result: ExecutionRunResult,
    ) -> ResponseEnvelope:
        snapshot = result.snapshot
        self._require_fund_child_lineage(
            snapshot.run_id,
            user_id=request.user_id,
            tenant_id=request.tenant_id,
        )
        response_status = snapshot.status
        artifacts = self.agent_os.inspect_run(snapshot.run_id).get("artifacts") or []
        final_ids = set(result.final_artifact_ids)
        # RunStatus also covers initial states. ResponseEnvelope owns admission
        # to the smaller set of response statuses and its original validation errors.
        return ResponseEnvelope.model_validate({
            "request_id": snapshot.request_id,
            "run_id": snapshot.run_id,
            "intent": self._intent(snapshot),
            "status": response_status,
            "message": runtime_status_message(snapshot.status),
            "progress": ProgressState(
                current_phase="execution_graph",
                latest_event=f"graph_run_{snapshot.status}",
                status_message=runtime_status_message(snapshot.status),
                percent=100 if snapshot.status in {"completed", "completed_partial", "failed", "cancelled", "timed_out", "gated"} else 0,
            ),
            "result": {
                "protocol": "agent_os",
                "graph_id": snapshot.graph.graph_id,
                "graph_revision": snapshot.graph.revision,
                "artifact_ids": list(result.artifact_ids),
                "final_artifact_ids": list(result.final_artifact_ids),
                "tool_call_count": snapshot.tool_call_count,
            },
            "artifacts": [
                artifact for artifact in artifacts
                if str(artifact.get("artifact_id") or "") in final_ids
                or artifact.get("artifact_type") == "assistant_message"
            ],
        })

__all__ = ["AgentOSRunService"]
