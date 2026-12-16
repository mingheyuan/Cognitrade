"""Background workers, file leases and completion delivery for Agent OS runs."""

from __future__ import annotations

import contextlib
import json
import os
from abc import ABC, abstractmethod
from collections.abc import Mapping
from concurrent.futures import Future, ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from pathlib import Path
from threading import RLock
from typing import Literal, Protocol, cast

from research_system.api.run_access import RunAccess
from research_system.common import isolate_optional_operation, parse_optional_record
from research_system.runtime import (
    localize_runtime_error,
    parse_utc_datetime,
    read_json,
    record_runtime_failure,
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


class ChatCompletion(Protocol):
    def __call__(self, *, thread_id: str, response: ResponseEnvelope) -> object: ...


def parse_pending_owner(payload: object) -> Literal["holdings", "report", "run"]:
    """Route before validation so fund children keep their own concurrency budget."""
    record = parse_optional_record(payload)
    if record is not None:
        constraints = parse_optional_record(record.get("constraints"))
        if constraints is not None:
            if constraints.get("fund_holding_report_child") is True:
                return "holdings"
            if constraints.get("data_source_mode") == "bundle_only" or constraints.get(
                "report_manifest_id"
            ):
                return "report"
        slots = parse_optional_record(record.get("slots"))
        if slots is not None and slots.get("report_data_manifest"):
            return "report"
    return "run"


def parse_pending_request(payload: object) -> RequestEnvelope:
    request = RequestEnvelope.model_validate(payload or {})
    constraints = request.constraints
    # A compacted DB reference must reload its exact pinned snapshots at preflight.
    if (
        str(constraints.get("data_source_mode") or "") == "bundle_only"
        and not request.slots.get("snapshots")
        and constraints.get("report_manifest_id")
        and constraints.get("report_manifest_hash")
    ):
        restored = dict(constraints)
        del restored["data_source_mode"]
        return request.model_copy(update={"constraints": restored}, deep=False)
    return request


def parse_failed_request_id(payload: object) -> str:
    record = cast(Mapping[str, object], payload or {})
    return str(record.get("request_id") or "unknown")


def _parse_chat_thread(payload: object) -> str | None:
    record = parse_optional_record(payload)
    if record is not None:
        constraints = parse_optional_record(record.get("constraints"))
        if constraints is not None and constraints.get("background"):
            slots = parse_optional_record(record.get("slots"))
            chat_id = slots.get("chat_thread_id") if slots is not None else None
            return str(record.get("thread_id") or chat_id or "").strip()
    return None


class BackgroundRuns(RunAccess, ABC):
    _LEASE_FILE = "agent_os_worker_lease.json"
    _worker_id: str
    _lease_seconds: float
    _chat_completion_callback: ChatCompletion | None
    _background_executor: ThreadPoolExecutor
    _background_futures: dict[str, Future[ResponseEnvelope | None]]
    _background_lock: RLock

    @abstractmethod
    def _response(
        self, request: RequestEnvelope, result: ExecutionRunResult
    ) -> ResponseEnvelope: ...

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
        future.add_done_callback(lambda _future: self._forget_background(run_id))

    def _run_background(
        self, run_id: str, request: RequestEnvelope
    ) -> ResponseEnvelope | None:
        try:
            detail = self.agent_os.inspect_run(run_id, include_artifacts=False)
            if detail.get("mode") == "pending":
                response = self.agent_os.handle_request(request, run_id=run_id)
                self._persist_background_response(response)
                return response
            if detail.get("mode") == "core":
                state = MainAgentState.model_validate(detail["snapshot"])
                if state.status in {
                    "completed",
                    "completed_partial",
                    "failed",
                    "cancelled",
                    "timed_out",
                }:
                    return None
                core_request, decision = self.agent_os._load_core_request(run_id)
                _, response = self.agent_os._resume_core_task(
                    request=core_request,
                    decision=decision,
                    state=state,
                )
                self._persist_background_response(response)
                return response
            snapshot = ExecutionRunSnapshot.model_validate(detail["snapshot"])
            if snapshot.status in {
                "completed",
                "completed_partial",
                "failed",
                "cancelled",
                "timed_out",
                "gated",
            }:
                return None
            result = self.agent_os.resume(run_id)
            request = self._request_envelope(run_id)
            response = self._response(request, result)
            self._persist_background_response(response)
        except Exception as exc:  # noqa: BLE001 - A background worker owns the terminal failure record.
            record_runtime_failure("runs.background", exc)
            self._mark_background_failed(
                run_id,
                request_id=request.request_id,
                error=f"{exc.__class__.__name__}: {exc}",
            )
            return None
        else:
            return response
        finally:
            self._release_background_lease(run_id)

    def _persist_background_response(self, response: ResponseEnvelope) -> None:
        # TurnRunner.finalize owns canonical response persistence.  This
        # adapter only publishes the completion to Chat/background observers.
        callback = self._chat_completion_callback
        if callback is None or response.status == "running":
            return
        with isolate_optional_operation("runs.notify_chat"):
            root = self.agent_os.run_store.load_run_paths(str(response.run_id)).root
            thread_id = _parse_chat_thread(read_json(root / "request.json"))
            if thread_id:
                callback(thread_id=thread_id, response=response)

    def _background_root(self, run_id: str) -> Path | None:
        try:
            root = self.agent_os.run_store.load_run_paths(run_id).root
        except FileNotFoundError:
            # Runs removed between enumeration and claim have no state left to update.
            root = None
        return root

    def _claim_background_lease(self, run_id: str) -> bool:
        root = self._background_root(run_id)
        if root is None:
            return False
        lease_path = root / self._LEASE_FILE
        now = datetime.now(UTC)
        existing = parse_optional_record(read_json(lease_path))
        if existing is not None:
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
            # A concurrent owner won the exclusive create.
            claimed = False
        else:
            with contextlib.ExitStack() as rollback:
                rollback.callback(lease_path.unlink, missing_ok=True)
                with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
                    json.dump(payload, handle, ensure_ascii=True, indent=2)
                    handle.write("\n")
                rollback.pop_all()
            claimed = True
        return claimed

    def _release_background_lease(self, run_id: str) -> None:
        root = self._background_root(run_id)
        if root is None:
            return
        lease_path = root / self._LEASE_FILE
        lease = parse_optional_record(read_json(lease_path))
        if lease is not None and lease.get("worker_id") == self._worker_id:
            lease_path.unlink(missing_ok=True)

    def _mark_background_failed(
        self, run_id: str, *, request_id: str, error: str
    ) -> None:
        root = self._background_root(run_id)
        if root is None:
            return
        public_error = localize_runtime_error(
            error, fallback="Agent OS 后台运行未能完成。"
        )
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
