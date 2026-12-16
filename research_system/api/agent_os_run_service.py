from __future__ import annotations

import contextlib
import json
import os
from abc import ABC, abstractmethod
from collections import Counter, OrderedDict
from collections.abc import Callable, Iterable, Mapping
from concurrent.futures import Future, ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from threading import RLock
from typing import Any, Protocol, TypedDict, cast

from research_system.market_data import ReportInputService
from research_system.runtime import (
    AgentOS,
    Settings,
    generate_ulid,
    localize_runtime_error,
    localize_runtime_event,
    parse_utc_datetime,
    read_json,
    read_jsonl,
    record_runtime_failure,
    runtime_status_message,
    write_json,
)
from research_system.schemas import (
    ExecutionRunResult,
    ExecutionRunSnapshot,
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


class _ChatCompletion(Protocol):
    def __call__(self, *, thread_id: str, response: ResponseEnvelope) -> object: ...


class _ResumableBatch(TypedDict):
    status: str
    holdings: list[Mapping[str, object]]


class _BatchViews(Protocol):
    def is_batch(self, run_id: str) -> bool: ...
    def is_hidden_child(self, run_id: str) -> bool: ...
    def require_child_report_lineage(
        self, child_run_id: str, *, user_id: str | None, tenant_id: str | None,
    ) -> None: ...
    def history_row(self, batch_id: str) -> dict[str, object]: ...
    def detail(
        self, batch_id: str, *, user_id: str | None, tenant_id: str | None,
    ) -> dict[str, object]: ...
    def run_detail(
        self, batch_id: str, *, user_id: str | None, tenant_id: str | None,
    ) -> dict[str, object]: ...
    def artifacts(
        self, batch_id: str, *, artifact_type: str | None = ..., status: str | None,
        user_id: str | None, tenant_id: str | None,
    ) -> dict[str, object]: ...
    def trace(self, batch_id: str, **scope: str | None) -> dict[str, object]: ...
    def steps(self, batch_id: str, **scope: str | None) -> dict[str, object]: ...
    def metrics(self, batch_id: str, **scope: str | None) -> dict[str, object]: ...
    def cancel(
        self, batch_id: str, *, user_id: str | None, tenant_id: str | None,
    ) -> dict[str, object]: ...


class AgentOSRunService:
    """Versioned API adapter backed exclusively by canonical Agent OS state."""

    identity_scoped = True
    _LEASE_FILE = "agent_os_worker_lease.json"
    _REPLAY_CACHE_MAX = 16
    _REPLAY_WATCHED_FILES = (
        "execution_snapshot.json",
        "turn_state.json",
        "task_state.json",
        "main_agent_state.json",
        "artifact_board.jsonl",
        "events.jsonl",
        "execution_events.jsonl",
        "agent_os_request.json",
        "request.json",
        "run_state.json",
        "agent_os_pending.json",
    )

    def __init__(self, agent_os: AgentOS) -> None:
        self.agent_os = agent_os
        # Embedded runtimes can omit either of the two scheduling limits.
        settings = agent_os.settings
        workers = settings.max_child_threads_per_turn if type(settings) is Settings else getattr(
            settings, "max_child_threads_per_turn", 4,
        )
        self._background_executor = ThreadPoolExecutor(max_workers=max(1, int(workers)))
        self._background_futures: dict[str, Future] = {}
        self._background_lock = RLock()
        self._replay_cache: OrderedDict[str, tuple[tuple[Any, ...], dict[str, Any]]] = OrderedDict()
        self._replay_cache_lock = RLock()
        self._worker_id = f"api-worker:{generate_ulid()}"
        self._chat_completion_callback: _ChatCompletion | None = None
        self._fund_holding_reports: _BatchViews | None = None
        self._report_inputs: _ReportFreezer | None = None
        self._deferred_report_recovery = False
        settings = agent_os.settings
        timeout = settings.run_timeout_seconds if type(settings) is Settings else getattr(
            settings, "run_timeout_seconds", 300.0,
        )
        self._lease_seconds = max(float(timeout) * 2.0, 60.0)
        self._recover_pending_runs()

    def bind_chat_completion(self, callback: _ChatCompletion | None) -> None:
        """Bind an optional transport callback for completed background runs."""
        self._chat_completion_callback = callback

    def bind_fund_holding_reports(self, service: _BatchViews | None) -> None:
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

    def _require_fund_child_lineage(
        self,
        run_id: str,
        *,
        user_id: str | None,
        tenant_id: str | None,
    ) -> None:
        """Apply one fail-closed guard to every hidden-child delivery surface."""

        holding_reports = self._fund_holding_reports
        if holding_reports is None or not holding_reports.is_hidden_child(run_id):
            return
        holding_reports.require_child_report_lineage(
            run_id,
            user_id=user_id,
            tenant_id=tenant_id,
        )

    def run(self, request: RequestEnvelope, *, run_id: str | None = None) -> ResponseEnvelope:
        if bool((request.constraints or {}).get("background")):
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

    def close(self) -> None:
        # A worker may have completed the Turn state transition but still be
        # releasing its lease in ``finally``. Wait here so callers can safely
        # dispose the RunStore (notably on Windows, where an open lease file
        # prevents directory cleanup).
        self._background_executor.shutdown(wait=True, cancel_futures=False)

    def _forget_background(self, run_id: str) -> None:
        with self._background_lock:
            self._background_futures.pop(run_id, None)

    def _submit_background_worker(self, run_id: str, request: RequestEnvelope) -> None:
        if not self._claim_background_lease(run_id):
            return
        future = self._background_executor.submit(self._run_background, run_id, request)
        with self._background_lock:
            self._background_futures[run_id] = future
        future.add_done_callback(lambda _future, key=run_id: self._forget_background(key))

    def _recover_pending_runs(self) -> None:
        runs_root = self.agent_os.settings.runs_root
        if not runs_root.exists():
            return
        for run_root in sorted(runs_root.iterdir()):
            if not run_root.is_dir() or read_json(run_root / "response.json") is not None:
                continue
            if read_json(run_root / "agent_os_pending.json") is None:
                continue
            request_payload = read_json(run_root / "request.json") or {}
            constraints = request_payload.get("constraints") if isinstance(request_payload, dict) else None
            if isinstance(constraints, dict) and constraints.get("fund_holding_report_child") is True:
                # The dedicated holding-report coordinator owns recovery and its
                # independent concurrency limit for these child Runs.
                continue
            slots = request_payload.get("slots") if isinstance(request_payload, dict) else None
            if self._report_inputs is None and (
                (isinstance(slots, dict) and slots.get("report_data_manifest"))
                or (
                    isinstance(constraints, dict)
                    and (
                        constraints.get("data_source_mode") == "bundle_only"
                        or bool(constraints.get("report_manifest_id"))
                    )
                )
            ):
                # API construction precedes the report-input binding. Do not
                # race cached report execution against its safety boundary.
                self._deferred_report_recovery = True
                continue
            request_payload: dict[str, Any] = {}
            try:
                request_payload = read_json(run_root / "request.json")
                request = RequestEnvelope.model_validate(request_payload or {})
                # If request.json was compacted for a pinned DB manifest before
                # the worker started, clear bundle_only so handle_request's
                # preflight cleanly reloads the exact pinned manifest from DB.
                req_constraints = dict(request.constraints or {})
                req_slots = dict(request.slots or {})
                if (
                    str(req_constraints.get("data_source_mode") or "") == "bundle_only"
                    and not req_slots.get("snapshots")
                    and req_constraints.get("report_manifest_id")
                    and req_constraints.get("report_manifest_hash")
                ):
                    req_constraints.pop("data_source_mode", None)
                    request = request.model_copy(
                        update={"constraints": req_constraints},
                        deep=False,
                    )
                self.agent_os.adopt_prepared_run(run_root.name)
                self._submit_background_worker(run_root.name, request)
            except Exception as exc:  # noqa: BLE001 - Recovery of one pending run must not stop the scan.
                record_runtime_failure("runs.recover", exc)
                self._mark_background_failed(
                    run_root.name,
                    request_id=str((request_payload or {}).get("request_id") or "unknown"),
                    error="后台运行预留记录无法恢复",
                )

    def _run_background(self, run_id: str, request: RequestEnvelope):
        try:
            detail = self.agent_os.inspect_run(run_id, include_artifacts=False)
            if detail.get("mode") == "pending":
                response = self.agent_os.handle_request(request, run_id=run_id)
                self._persist_background_response(response)
                return response
            if detail.get("mode") == "core":
                state = MainAgentState.model_validate(detail["snapshot"])
                if state.status in {"completed", "completed_partial", "failed", "cancelled", "timed_out"}:
                    return None
                core_request, decision = self.agent_os._load_core_request(run_id)
                result, response = self.agent_os._resume_core_task(
                    request=core_request,
                    decision=decision,
                    state=state,
                )
                self._persist_background_response(response)
                return response
            snapshot = ExecutionRunSnapshot.model_validate(detail["snapshot"])
            if snapshot.status in {"completed", "completed_partial", "failed", "cancelled", "timed_out", "gated"}:
                return None
            result = self.agent_os.resume(run_id)
            request = self._request_envelope(run_id)
            response = self._response(request, result)
            self._persist_background_response(response)
            return response
        except Exception as exc:  # noqa: BLE001 - A background worker owns the terminal failure record.
            record_runtime_failure("runs.background", exc)
            self._mark_background_failed(
                run_id,
                request_id=request.request_id,
                error=f"{exc.__class__.__name__}: {exc}",
            )
            return None
        finally:
            self._release_background_lease(run_id)

    def _persist_background_response(self, response: ResponseEnvelope) -> None:
        # TurnRunner.finalize owns canonical response persistence.  This
        # adapter only publishes the completion to Chat/background observers.
        callback = self._chat_completion_callback
        if callback is None or response.status == "running":
            return
        try:
            root = self.agent_os.run_store.load_run_paths(str(response.run_id)).root
            request_payload = read_json(root / "request.json")
            if not isinstance(request_payload, dict):
                return
            constraints = request_payload.get("constraints")
            if not isinstance(constraints, dict) or not constraints.get("background"):
                return
            slots = request_payload.get("slots")
            slots = slots if isinstance(slots, dict) else {}
            thread_id = str(
                request_payload.get("thread_id")
                or slots.get("chat_thread_id")
                or ""
            ).strip()
            if thread_id:
                callback(thread_id=thread_id, response=response)
        except Exception as exc:  # noqa: BLE001 - Chat transport cannot invalidate a committed response.
            record_runtime_failure("runs.notify_chat", exc)

    def _claim_background_lease(self, run_id: str) -> bool:
        try:
            root = self.agent_os.run_store.load_run_paths(run_id).root
        except FileNotFoundError:
            return False
        lease_path = root / self._LEASE_FILE
        now = datetime.now(timezone.utc)
        existing = read_json(lease_path)
        if isinstance(existing, dict):
            expires_at = parse_utc_datetime(existing.get("expires_at"))
            if expires_at is not None and expires_at > now:
                return False
            with contextlib.suppress(FileNotFoundError):
                lease_path.unlink()
        payload = {
            "worker_id": self._worker_id,
            "claimed_at": now.isoformat(),
            "expires_at": (now + timedelta(seconds=self._lease_seconds)).isoformat(),
        }
        try:
            descriptor = os.open(
                lease_path,
                os.O_CREAT | os.O_EXCL | os.O_WRONLY,
            )
        except FileExistsError:
            return False
        with contextlib.ExitStack() as rollback:
            rollback.callback(lease_path.unlink, missing_ok=True)
            with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
                json.dump(payload, handle, ensure_ascii=True, indent=2)
                handle.write("\n")
            rollback.pop_all()
        return True

    def _release_background_lease(self, run_id: str) -> None:
        try:
            root = self.agent_os.run_store.load_run_paths(run_id).root
        except FileNotFoundError:
            return
        lease_path = root / self._LEASE_FILE
        lease = read_json(lease_path)
        if isinstance(lease, dict) and lease.get("worker_id") == self._worker_id:
            lease_path.unlink(missing_ok=True)

    def _decorate_history_row(
        self,
        run_id: str,
        detail: dict[str, Any],
        row: dict[str, Any],
    ) -> dict[str, Any]:
        message = self._history_message(run_id, detail)
        status = str(row.get("status") or "unknown")
        return {
            **row,
            "turn_id": (detail.get("turn") or {}).get("turn_id"),
            "task_type": (detail.get("turn") or {}).get("task_type") or (detail.get("task") or {}).get("task_type"),
            "execution_mode": (detail.get("turn") or {}).get("execution_mode") or (detail.get("task") or {}).get("execution_mode"),
            "task_selection": (detail.get("turn") or {}).get("task_selection") or {},
            "child_turn_ids": [
                item.get("child_turn_id")
                for item in list((detail.get("turn") or {}).get("child_turns") or [])
                if isinstance(item, dict) and item.get("child_turn_id")
            ],
            "message": message,
            "display_summary": f"{status}: {message}" if message else f"{status}: Agent OS run",
        }

    def _history_message(self, run_id: str, detail: dict[str, Any]) -> str:
        state = detail.get("snapshot") or {}
        if detail.get("mode") == "core":
            message = str(state.get("assistant_message") or "").strip()
            if message:
                return message
        if detail.get("mode") == "pending":
            message = str(state.get("clarification_question") or "").strip()
            if message:
                return message
        for artifact in reversed(detail.get("artifacts") or []):
            if not isinstance(artifact, dict):
                continue
            content = artifact.get("content")
            if not isinstance(content, dict):
                continue
            artifact_type = str(artifact.get("artifact_type") or "")
            if artifact_type == "assistant_message" and content.get("message"):
                return str(content["message"]).strip()
            if artifact_type == "research_report":
                report_message = content.get("conclusion") or content.get("summary")
                if report_message:
                    return str(report_message).strip()
        response = read_json(self.agent_os.run_store.load_run_paths(run_id).root / "response.json")
        if isinstance(response, dict) and response.get("message"):
            return str(response["message"]).strip()
        request = detail.get("request") or {}
        return str(request.get("user_query") or "").strip()

    def _mark_background_failed(self, run_id: str, *, request_id: str, error: str) -> None:
        try:
            root = self.agent_os.run_store.load_run_paths(run_id).root
        except FileNotFoundError:
            return
        public_error = localize_runtime_error(error, fallback="Agent OS 后台运行未能完成。")
        write_json(
            root / "run_state.json",
            {
                "run_id": run_id,
                "request_id": request_id,
                "status": "failed",
                "error": error,
            },
        )
        write_json(
            root / "response.json",
            ResponseEnvelope(
                request_id=request_id,
                run_id=run_id,
                status="failed",
                message="Agent OS 后台运行未能完成。",
                progress=ProgressState(
                    current_phase="background_recovery",
                    active_agent="main_agent",
                    latest_event="background_failed",
                    status_message=public_error,
                    percent=100,
                ),
                errors=[public_error],
            ).model_dump(mode="json"),
        )

    def history(
        self,
        *,
        user_id: str | None = None,
        tenant_id: str | None = None,
    ) -> list[dict[str, Any]]:
        rows: list[dict[str, Any]] = []
        for row in self.agent_os.run_store.list_runs():
            run_id = str(row.get("run_id") or "").strip()
            if not run_id:
                continue
            if not self._run_matches_scope(run_id, user_id=user_id, tenant_id=tenant_id):
                continue
            holding_reports = self._fund_holding_reports
            if holding_reports is not None and holding_reports.is_hidden_child(run_id):
                continue
            if holding_reports is not None and holding_reports.is_batch(run_id):
                rows.append(holding_reports.history_row(run_id))
                continue
            try:
                detail = self.agent_os.inspect_run(run_id)
            except (FileNotFoundError, KeyError, ValueError):
                continue
            if detail.get("mode") == "pending":
                state = dict(detail.get("snapshot") or {})
                rows.append(self._decorate_history_row(run_id, detail,
                    {
                        "run_id": run_id,
                        "request_id": state.get("request_id"),
                        "intent": state.get("intent") or "agent_os.pending",
                        "domain_id": None,
                        "mode": "pending",
                        "status": state.get("status", "received"),
                        "graph_id": None,
                        "graph_revision": None,
                        "updated_at": state.get("updated_at"),
                    }
                ))
                continue
            if detail.get("mode") == "core":
                state = MainAgentState.model_validate(detail["snapshot"])
                rows.append(self._decorate_history_row(run_id, detail,
                    {
                        "run_id": run_id,
                        "request_id": state.request_id,
                        "intent": state.intent or "core.conversation.answer",
                        "domain_id": None,
                        "mode": "core",
                        "status": state.status,
                        "graph_id": None,
                        "graph_revision": None,
                        "updated_at": state.updated_at,
                    }
                ))
                continue
            snapshot = ExecutionRunSnapshot.model_validate(detail["snapshot"])
            rows.append(self._decorate_history_row(run_id, detail,
                {
                    "run_id": run_id,
                    "request_id": snapshot.request_id,
                    "intent": self._intent(snapshot),
                    "domain_id": snapshot.graph.domain_id,
                    "mode": "graph",
                    "status": snapshot.status,
                    "graph_id": snapshot.graph.graph_id,
                    "graph_revision": snapshot.graph.revision,
                    "updated_at": snapshot.updated_at,
                }
            ))
        return rows

    def _run_stat_fingerprint(self, run_id: str) -> tuple[Any, ...] | None:
        try:
            root = self.agent_os.run_store.load_run_paths(run_id).root
        except OSError as exc:
            # Bypass the replay cache so the authoritative read decides run availability.
            record_runtime_failure("runs.stat_replay", exc)
            return None
        parts: list[Any] = []
        for name in self._REPLAY_WATCHED_FILES:
            path = root / name
            try:
                st = path.stat()
                parts.append((st.st_ino, st.st_size, st.st_mtime_ns))
            except OSError:
                parts.append(None)
        return tuple(parts)

    def replay(
        self,
        run_id: str,
        *,
        user_id: str | None = None,
        tenant_id: str | None = None,
    ) -> dict[str, Any]:
        self._assert_run_scope(run_id, user_id=user_id, tenant_id=tenant_id)
        holding_reports = self._fund_holding_reports
        if holding_reports is not None and holding_reports.is_batch(run_id):
            detail = holding_reports.run_detail(
                run_id,
                user_id=user_id,
                tenant_id=tenant_id,
            )
            return {**detail, "run_id": run_id, "events": self._execution_events(run_id)}
        self._require_fund_child_lineage(
            run_id,
            user_id=user_id,
            tenant_id=tenant_id,
        )
        fingerprint = self._run_stat_fingerprint(run_id)
        if fingerprint is not None:
            with self._replay_cache_lock:
                cached = self._replay_cache.get(run_id)
                if cached is not None and cached[0] == fingerprint:
                    self._replay_cache.move_to_end(run_id)
                    return dict(cached[1])
        detail = self.agent_os.inspect_run(run_id)
        if detail.get("mode") == "pending":
            payload = {
                "run_id": run_id,
                "mode": "pending",
                "request": detail.get("request"),
                "snapshot": detail.get("snapshot"),
                "artifacts": [],
                "task": detail.get("task"),
                "events": self._execution_events(run_id),
            }
        elif detail.get("mode") == "core":
            payload = {
                "run_id": run_id,
                "mode": "core",
                "request": detail.get("request"),
                "snapshot": detail.get("snapshot"),
                "artifacts": detail.get("artifacts") or [],
                "turn": detail.get("turn"),
                "task": detail.get("task"),
                "events": self._execution_events(run_id),
            }
        else:
            snapshot = self.agent_os.replay(run_id)
            payload = {
                "run_id": run_id,
                "request": detail.get("request"),
                "snapshot": snapshot.model_dump(mode="json"),
                "turn": detail.get("turn"),
                "task": detail.get("task"),
                "artifacts": detail.get("artifacts") or [],
                "events": self._execution_events(run_id),
            }
        if fingerprint is not None:
            with self._replay_cache_lock:
                self._replay_cache[run_id] = (fingerprint, payload)
                self._replay_cache.move_to_end(run_id)
                while len(self._replay_cache) > self._REPLAY_CACHE_MAX:
                    self._replay_cache.popitem(last=False)
        return dict(payload)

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

    def events(
        self,
        run_id: str,
        *,
        user_id: str | None = None,
        tenant_id: str | None = None,
    ) -> dict[str, Any]:
        self._assert_run_scope(run_id, user_id=user_id, tenant_id=tenant_id)
        holding_reports = self._fund_holding_reports
        if holding_reports is not None and holding_reports.is_batch(run_id):
            batch = holding_reports.detail(run_id, user_id=user_id, tenant_id=tenant_id)
            events = self._execution_events(run_id)
            return {
                "run_id": run_id,
                "mode": "fund_holding_batch",
                "status": batch["status"],
                "turn": None,
                "task_selection": {},
                "events": events,
                "event_counts": {
                    "events": len(events),
                    "distinct_event_types": len({str(event.get("event_type") or "") for event in events}),
                },
            }
        detail = self.agent_os.inspect_run(run_id, include_artifacts=False)
        events = self._execution_events(run_id)
        turn = detail.get("turn") or {}
        status = (
            detail.get("snapshot", {}).get("status")
            if detail.get("mode") == "pending"
            else str(turn.get("status") or "")
            if turn
            else MainAgentState.model_validate(detail["snapshot"]).status
            if detail.get("mode") == "core"
            else self._snapshot(run_id).status
        )
        return {
            "run_id": run_id,
            "mode": detail.get("mode", "graph"),
            "status": status,
            "turn": turn,
            "task_selection": turn.get("task_selection") or {},
            "events": events,
            "event_counts": {
                "events": len(events),
                "distinct_event_types": len(
                    {str(event.get("event_type") or "") for event in events}
                ),
            },
        }

    def trace(
        self,
        run_id: str,
        *,
        user_id: str | None = None,
        tenant_id: str | None = None,
    ) -> dict[str, Any]:
        self._assert_run_scope(run_id, user_id=user_id, tenant_id=tenant_id)
        holding_reports = self._fund_holding_reports
        if holding_reports is not None and holding_reports.is_batch(run_id):
            return holding_reports.trace(run_id, user_id=user_id, tenant_id=tenant_id)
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
                "request": detail.get("request"),
                "snapshot": detail.get("snapshot"),
                "turn": detail.get("turn"),
                "artifacts": [],
                "dynamic_trace": self._execution_events(run_id),
                "event_counts": {"events": len(self._execution_events(run_id)), "graph_events": 0},
            }
        if detail.get("mode") == "core":
            events = self._execution_events(run_id)
            return {
                "run_id": run_id,
                "mode": "core",
                "request": detail.get("request"),
                "snapshot": detail.get("snapshot"),
                "turn": detail.get("turn"),
                "artifacts": detail.get("artifacts") or [],
                "dynamic_trace": events,
                "event_counts": {"events": len(events), "graph_events": 0},
            }
        snapshot = self._snapshot(run_id)
        events = self._execution_events(run_id)
        return {
            "run_id": run_id,
            "request": detail.get("request"),
            "snapshot": snapshot.model_dump(mode="json"),
            "turn": detail.get("turn"),
            "artifacts": detail.get("artifacts") or [],
            "dynamic_trace": events,
            "event_counts": {
                "events": len(events),
                "graph_events": len(events),
            },
        }

    def steps(
        self,
        run_id: str,
        *,
        user_id: str | None = None,
        tenant_id: str | None = None,
    ) -> dict[str, Any]:
        self._assert_run_scope(run_id, user_id=user_id, tenant_id=tenant_id)
        holding_reports = self._fund_holding_reports
        if holding_reports is not None and holding_reports.is_batch(run_id):
            return holding_reports.steps(run_id, user_id=user_id, tenant_id=tenant_id)
        detail = self.agent_os.inspect_run(run_id, include_artifacts=False)
        if detail.get("mode") == "pending":
            return {
                "run_id": run_id,
                "mode": "pending",
                "graph_id": None,
                "domain_id": None,
                "intent": (detail.get("snapshot") or {}).get("intent"),
                "strategy": "background_pending",
                "revision": None,
                "notes": [],
                "status": (detail.get("snapshot") or {}).get("status", "received"),
                "steps": [],
                "step_counts": {"total": 0, "active": 0, "completed": 0, "pending": 0},
                "status_counts": {},
            }
        if detail.get("mode") == "core":
            state = MainAgentState.model_validate(detail["snapshot"])
            turn = detail.get("turn") or {}
            status = str(turn.get("status") or state.status)
            row = {
                "step_index": 1,
                "node_id": "main_agent",
                "node_kind": "agent",
                "capability": "core.conversation.answer",
                "executor": "main_agent",
                "status": status,
                "depends_on": [],
                "tags": ["core", "main_agent"],
                "input_artifact_types": ["request"],
                "output_artifact_types": ["assistant_message"],
                "turn_id": turn.get("turn_id"),
                "task_type": turn.get("task_type") or "regular",
                "execution_mode": turn.get("execution_mode") or state.mode,
            }
            return {
                "run_id": run_id,
                "mode": "core",
                "graph_id": None,
                "domain_id": None,
                "intent": state.intent or "core.conversation.answer",
                "strategy": "core_agent_loop",
                "revision": None,
                "notes": [],
                "status": status,
                "steps": [row],
                "step_counts": {
                    "total": 1,
                    "active": 1 if status == "running" else 0,
                    "completed": 1 if status == "completed" else 0,
                    "pending": 0,
                },
                "status_counts": {status: 1},
                "turn": turn,
                "task_selection": turn.get("task_selection") or {},
            }
        snapshot = self._snapshot(run_id)
        live_node_status: dict[str, str] = {}
        live_node_progress: dict[str, dict[str, Any]] = {}
        for event in self._execution_events(run_id):
            node_id = str(event.get("node_id") or "").strip()
            if not node_id:
                continue
            event_type = str(event.get("event_type") or "")
            if event_type == "graph_node_started":
                live_node_status[node_id] = "running"
            elif event_type == "graph_node_completed":
                live_node_status[node_id] = "completed"
            elif event_type == "graph_node_failed":
                live_node_status[node_id] = "failed"
            elif event_type == "graph_node_blocked":
                live_node_status[node_id] = "blocked"
            if event_type == "agent_progress":
                live_node_progress[node_id] = event
        rows = [
            {
                "step_index": index,
                "node_id": node.node_id,
                "node_kind": node.node_kind,
                "capability": node.capability,
                "executor": node.executor,
                "objective": node.objective,
                "status": (
                    live_node_status.get(node.node_id)
                    or (
                        snapshot.node_states[node.node_id].status
                        if node.node_id in snapshot.node_states
                        else node.status
                    )
                ),
                "depends_on": list(node.depends_on),
                "tags": list(node.tags),
                "input_artifact_types": [port.artifact_type for port in node.consumes],
                "output_artifact_types": [port.artifact_type for port in node.produces],
                "turn_id": (detail.get("turn") or {}).get("turn_id"),
                "task_type": (detail.get("turn") or {}).get("task_type") or "regular",
                "execution_mode": (detail.get("turn") or {}).get("execution_mode") or "graph",
                **(
                    {
                        "current_action": live_node_progress[node.node_id].get("current_action"),
                        "next_action": live_node_progress[node.node_id].get("next_action"),
                        "progress_phase": live_node_progress[node.node_id].get("phase"),
                        "progress_percent": live_node_progress[node.node_id].get("progress_percent"),
                        "stage_index": live_node_progress[node.node_id].get("stage_index"),
                        "stage_total": live_node_progress[node.node_id].get("stage_total"),
                        "completed_stages": live_node_progress[node.node_id].get("completed_stages"),
                        "stage_phase": live_node_progress[node.node_id].get("stage_phase"),
                    }
                    if node.node_id in live_node_progress
                    else {}
                ),
            }
            for index, node in enumerate(snapshot.graph.nodes, start=1)
        ]
        status_counts = Counter(row["status"] for row in rows)
        return {
            "run_id": run_id,
            "turn": detail.get("turn"),
            "graph_id": snapshot.graph.graph_id,
            "domain_id": snapshot.graph.domain_id,
            "intent": self._intent(snapshot),
            "strategy": snapshot.graph.strategy,
            "revision": snapshot.graph.revision,
            "notes": list(snapshot.graph.notes),
            "status": snapshot.status,
            "steps": rows,
            "step_counts": {
                "total": len(rows),
                "active": status_counts.get("running", 0),
                "completed": status_counts.get("completed", 0),
                "pending": status_counts.get("pending", 0),
            },
            "status_counts": dict(status_counts),
            "task_selection": (detail.get("turn") or {}).get("task_selection") or {},
        }

    def metrics(
        self,
        run_id: str,
        *,
        user_id: str | None = None,
        tenant_id: str | None = None,
    ) -> dict[str, Any]:
        self._assert_run_scope(run_id, user_id=user_id, tenant_id=tenant_id)
        holding_reports = self._fund_holding_reports
        if holding_reports is not None and holding_reports.is_batch(run_id):
            return holding_reports.metrics(run_id, user_id=user_id, tenant_id=tenant_id)
        detail = self.agent_os.inspect_run(run_id, include_artifacts=False)
        event_counts = Counter(
            str(event.get("event_type") or "")
            for event in self._execution_events(run_id)
        )
        if detail.get("mode") == "pending":
            return {
                "run_id": run_id,
                "mode": "pending",
                "status": (detail.get("snapshot") or {}).get("status", "received"),
                "counts": {
                    "nodes": 0,
                    "subagents": 0,
                    "completed_nodes": 0,
                    "failed_nodes": 0,
                    "artifacts": 0,
                    "gates": 0,
                    "tool_calls": 0,
                },
                "tool_call_count": 0,
                "usage": {"tokens": 0, "cost": 0.0, "duration_seconds": 0.0},
                "node_status_counts": {},
                "event_type_counts": dict(event_counts),
                "graph_event_counts": {},
            }
        if detail.get("mode") == "core":
            state = MainAgentState.model_validate(detail["snapshot"])
            turn = detail.get("turn") or {}
            status = str(turn.get("status") or state.status)
            return {
                "run_id": run_id,
                "mode": "core",
                "status": status,
                "turn": turn,
                "counts": {
                    "nodes": 0,
                    "subagents": 0,
                    "completed_nodes": 0,
                    "failed_nodes": 1 if status == "failed" else 0,
                    "artifacts": self.agent_os.count_artifacts(run_id),
                    "gates": 0,
                    "tool_calls": len(state.tool_call_ids),
                },
                "tool_call_count": len(state.tool_call_ids),
                "usage": {"tokens": 0, "cost": 0.0, "duration_seconds": 0.0},
                "node_status_counts": {},
                "event_type_counts": dict(event_counts),
                "graph_event_counts": {},
            }
        snapshot = self._snapshot(run_id)
        node_status_counts = Counter(
            state.status for state in snapshot.node_states.values()
        )
        return {
            "run_id": run_id,
            "status": snapshot.status,
            "counts": {
                "nodes": len(snapshot.node_states),
                "subagents": sum(
                    1 for node in snapshot.graph.nodes
                    if node.node_kind == "subagent"
                ),
                "completed_nodes": node_status_counts.get("completed", 0),
                "failed_nodes": node_status_counts.get("failed", 0),
                "artifacts": self.agent_os.count_artifacts(run_id),
                "gates": len(snapshot.gate_evaluations),
                "tool_calls": snapshot.tool_call_count,
            },
            "tool_call_count": snapshot.tool_call_count,
            "usage": snapshot.usage.model_dump(mode="json"),
            "node_status_counts": dict(node_status_counts),
            "event_type_counts": dict(event_counts),
            "graph_event_counts": dict(event_counts),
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

    def thread_metrics(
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
            payload = holding_reports.metrics(run_id, user_id=user_id, tenant_id=tenant_id)
            payload.update({"thread_id": thread_id, "scope": "fund_holding_batch"})
            return payload
        detail = self.agent_os.inspect_run(run_id)
        if detail.get("mode") == "core":
            state = MainAgentState.model_validate(detail["snapshot"])
            if thread_id != state.thread_id:
                raise KeyError(f"thread not found: {thread_id}")
            payload = self.metrics(run_id, user_id=user_id, tenant_id=tenant_id)
            payload.update(
                {
                    "thread_id": thread_id,
                    "scope": "core_agent_loop",
                    "scope_thread_ids": [thread_id],
                }
            )
            return payload
        snapshot = self._snapshot(run_id)
        if thread_id != snapshot.thread_id:
            raise KeyError(f"thread not found: {thread_id}")
        payload = self.metrics(run_id, user_id=user_id, tenant_id=tenant_id)
        payload.update(
            {
                "thread_id": thread_id,
                "scope": "execution_graph",
                "scope_thread_ids": [thread_id],
            }
        )
        return payload

    def subagent(
        self,
        run_id: str,
        invocation_id: str,
        *,
        user_id: str | None = None,
        tenant_id: str | None = None,
    ) -> dict[str, Any]:
        self._assert_run_scope(run_id, user_id=user_id, tenant_id=tenant_id)
        detail = self.agent_os.inspect_run(run_id)
        if detail.get("mode") == "core":
            raise KeyError(f"subagent node not found: {invocation_id}")
        snapshot = self._snapshot(run_id)
        node = next(
            (node for node in snapshot.graph.nodes if node.node_id == invocation_id),
            None,
        )
        if node is None or node.node_kind != "subagent":
            raise KeyError(f"subagent node not found: {invocation_id}")
        state = snapshot.node_states[invocation_id]
        events = [
            event
            for event in self._execution_events(run_id)
            if str(event.get("node_id") or "") == invocation_id
        ]
        return {
            "run_id": run_id,
            "invocation_id": invocation_id,
            "node_id": node.node_id,
            "executor": node.executor,
            "capability": node.capability,
            "status": state.status,
            "attempt_count": state.attempt_count,
            "input_artifact_ids": list(state.input_artifact_ids),
            "output_artifact_ids": list(state.output_artifact_ids),
            "error": state.error,
            "events": events,
        }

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
            state = MainAgentState.model_validate(detail["snapshot"])
            turn_status = str((detail.get("turn") or {}).get("status") or "")
            if state.status == "paused" or turn_status in {
                "running",
                "paused",
                "waiting_approval",
                "gated",
                "timed_out",
                "failed",
                "cancelled",
            }:
                result = self.agent_os.resume(run_id)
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
        snapshot = self._snapshot(run_id)
        return {
            "run_id": run_id,
            "status": snapshot.status,
            "resumable": snapshot.status in {
                "running",
                "paused",
                "waiting_approval",
                "gated",
                "timed_out",
                "failed",
                "cancelled",
            },
            "resume_from": {
                "graph_revision": snapshot.graph.revision,
                "pending_nodes": [
                    node_id
                    for node_id, state in snapshot.node_states.items()
                    if state.status in {"pending", "waiting", "running"}
                ],
            },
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
        return ResponseEnvelope(
            request_id=snapshot.request_id,
            run_id=snapshot.run_id,
            intent=self._intent(snapshot),
            status=response_status,
            message=runtime_status_message(snapshot.status),
            progress=ProgressState(
                current_phase="execution_graph",
                latest_event=f"graph_run_{snapshot.status}",
                status_message=runtime_status_message(snapshot.status),
                percent=100 if snapshot.status in {"completed", "completed_partial", "failed", "cancelled", "timed_out", "gated"} else 0,
            ),
            result={
                "protocol": "agent_os",
                "graph_id": snapshot.graph.graph_id,
                "graph_revision": snapshot.graph.revision,
                "artifact_ids": list(result.artifact_ids),
                "final_artifact_ids": list(result.final_artifact_ids),
                "tool_call_count": snapshot.tool_call_count,
            },
            artifacts=[
                artifact for artifact in artifacts
                if str(artifact.get("artifact_id") or "") in final_ids
                or artifact.get("artifact_type") == "assistant_message"
            ],
        )

    def _snapshot(self, run_id: str) -> ExecutionRunSnapshot:
        detail = self.agent_os.inspect_run(run_id)
        if detail.get("mode") == "core":
            raise ValueError("core Agent Loop runs do not have an ExecutionGraph snapshot")
        return ExecutionRunSnapshot.model_validate(detail["snapshot"])

    def _run_matches_scope(
        self,
        run_id: str,
        *,
        user_id: str | None,
        tenant_id: str | None,
    ) -> bool:
        if user_id is None and tenant_id is None:
            return True
        try:
            request = read_json(self.agent_os.run_store.load_run_paths(run_id).request)
        except FileNotFoundError:
            return False
        if not isinstance(request, dict):
            return False
        if (
            request.get("user_id") in (None, "")
            and request.get("tenant_id") in (None, "")
            and user_id == "api_token"
            and tenant_id == "api_token"
        ):
            return True
        if user_id is not None and request.get("user_id") != user_id:
            return False
        return not (tenant_id is not None and request.get("tenant_id") != tenant_id)

    def _assert_run_scope(
        self,
        run_id: str,
        *,
        user_id: str | None,
        tenant_id: str | None,
    ) -> None:
        if not self._run_matches_scope(
            run_id,
            user_id=user_id,
            tenant_id=tenant_id,
        ):
            # Do not disclose whether a run exists in another principal's scope.
            raise FileNotFoundError(f"run not found: {run_id}")

    def _request_envelope(self, run_id: str) -> RequestEnvelope:
        root = self.agent_os.run_store.load_run_paths(run_id).root
        payload = read_json(root / "request.json")
        if not isinstance(payload, dict):
            raise ValueError(f"missing request payload: {run_id}")
        return RequestEnvelope.model_validate(payload)

    def _execution_events(self, run_id: str) -> list[dict[str, Any]]:
        root = self.agent_os.run_store.load_run_paths(run_id).root
        return [
            localize_runtime_event(row) for row in read_jsonl(root / "execution_events.jsonl")
            if isinstance(row, dict)
        ]

    def _thread_payload(
        self,
        run_id: str,
        snapshot: ExecutionRunSnapshot,
    ) -> dict[str, Any]:
        detail = self.agent_os.inspect_run(run_id)
        return {
            "run_id": run_id,
            "thread_id": snapshot.thread_id,
            "scope": "execution_graph",
            "scope_thread_ids": [snapshot.thread_id],
            "snapshot": snapshot.model_dump(mode="json"),
            "artifacts": detail.get("artifacts") or [],
            "events": self._execution_events(run_id),
        }

    @staticmethod
    def _intent(snapshot: ExecutionRunSnapshot) -> str:
        return str(
            snapshot.graph.metadata.get("intent")
            or snapshot.graph.intent
            or f"domain:{snapshot.graph.domain_id}"
        )


__all__ = ["AgentOSRunService"]
