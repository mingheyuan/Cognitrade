"""Lifecycle of a single holding report, including retry and durable reconciliation."""

from __future__ import annotations

from collections import Counter
from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Any, NamedTuple

from research_system.api.holding_batch_store import FundHoldingBatchNotFound
from research_system.api.holding_report_delivery import HoldingReportDelivery
from research_system.api.holding_report_inputs import (
    FundReportInputReader,
    HoldingPreflight,
)
from research_system.api.holding_report_recovery import (
    detail_status,
    failure_reason_code,
    recovery_decision,
    recovery_fingerprint,
    report_state,
)
from research_system.common import utc_now_iso
from research_system.market_data import ReportInputError
from research_system.runtime import (
    finance,
    localize_runtime_error,
    record_runtime_failure,
)
from research_system.schemas import RequestEnvelope

_DELIVERABLE_ITEM_STATUSES = {"completed"}
_RECOVERABLE_RUN_STATUSES = {
    "running",
    "paused",
    "waiting_approval",
    "gated",
    "timed_out",
    "failed",
    "cancelled",
}
_COMPLETE = {"completed", "completed_partial"}


class _Child(NamedTuple):
    batch_id: str
    symbol: str
    run_id: str


@dataclass
class _Attempt:
    child: _Child
    batch: dict[str, Any]
    retries: int
    limit: int
    status: str = "failed"
    available: bool = False
    gaps: list[str] = field(default_factory=list)
    error: str | None = None
    failure_code: str | None = None
    detail: Mapping[str, Any] = field(default_factory=dict)
    recovery: dict[str, object] | None = None

    def exhaust(self) -> None:
        self.status = "failed"
        self.gaps = list(
            dict.fromkeys([*self.gaps, "holding_stock_report_retry_exhausted"])
        )
        self.error = (
            "持仓股票报告自动恢复已达到上限"
            f"（{self.limit} 次），请检查数据缺口后手动重试。"
        )


def _mark_integrity_error(
    item: dict[str, object], state: Mapping[str, object], exc: ReportInputError
) -> None:
    item.update(
        {
            "status": "failed",
            "report_available": False,
            "completed_at": utc_now_iso(),
            "error": str(exc),
            "data_gap": [exc.code],
            "failure_reason_code": exc.code,
            "recovery": {
                "schema_version": "uzi-recovery-v1",
                "kind": "input_integrity",
                "action": "restore_frozen_input",
                "retryable": False,
                "manual_retryable": False,
                "dimensions": [],
                "stages": ["report_input"],
                "input_hash": state.get("_report_data_manifest_content_hash") or "",
                "reason_codes": [exc.code],
            },
        }
    )


def _mark_preflight_blocked(
    item: dict[str, object], preflight: HoldingPreflight
) -> None:
    content_hash = finance.report_recovery.content_hash
    blockers = preflight["input_blockers"]
    reasons = [
        str(row.get("reason_code") or "frozen_input_invalid") for row in blockers
    ]
    dimensions = sorted(
        {str(row.get("dimension") or row.get("dim") or "") for row in blockers} - {""}
    )
    item.update(
        {
            "status": "failed",
            "report_available": False,
            "completed_at": utc_now_iso(),
            "data_gap": ["input_preflight_blocked", *dimensions],
            "failure_reason_code": reasons[0] if reasons else "input_preflight_blocked",
            "error": "冻结报告输入不可安全读取，请修复输入引用：" + "、".join(reasons),
            "recovery": {
                "schema_version": "uzi-recovery-v1",
                "kind": "input_integrity",
                "action": "restore_frozen_input",
                "retryable": False,
                "manual_retryable": False,
                "dimensions": dimensions,
                "stages": ["report_input"],
                "input_hash": content_hash(preflight),
                "reason_codes": ["input_preflight_blocked"],
            },
        }
    )


class HoldingReportExecution(HoldingReportDelivery, FundReportInputReader):
    max_auto_retries: int
    _recovery_decision = staticmethod(recovery_decision)
    _recovery_fingerprint = staticmethod(recovery_fingerprint)
    _report_state = staticmethod(report_state)

    def _execute_item(self, batch_id: str, symbol: str, child_run_id: str) -> None:
        child = _Child(batch_id, symbol, child_run_id)
        with self._lock:
            attempt = self._start_child(child)
        if attempt is None:
            return
        try:
            self._execute_attempt(attempt)
        except Exception as exc:  # noqa: BLE001 - Each holding worker owns its terminal batch item.
            record_runtime_failure("holdings.execute_child", exc)
            self._reconcile_failure(attempt, exc)
        if not attempt.available and attempt.error is None:
            attempt.error = self._terminal_report_error(attempt.detail, attempt.status)
        with self._lock:
            self._finish_child(attempt)

    def _current_child(
        self, child: _Child
    ) -> tuple[dict[str, Any], dict[str, Any]] | None:
        try:
            state = self._load_batch(child.batch_id)
        except FundHoldingBatchNotFound:
            # A removed batch no longer owns the worker's result.
            state = None
        if state is None:
            return None
        item = self._item(state, symbol=child.symbol, child_run_id=child.run_id)
        return (state, item) if item is not None else None

    def _start_child(self, child: _Child) -> _Attempt | None:
        current = self._current_child(child)
        if current is None:
            return None
        state, item = current
        if item["status"] not in {"queued", "running"}:
            return None
        if self._has_manifest(state) and self.report_input_service is None:
            # Binding the report boundary will resume this persisted child.
            return None
        if state.get("cancel_requested"):
            item["status"] = "cancelled"
            item["completed_at"] = utc_now_iso()
            self._refresh_parent_status(state)
            self._write_batch(state, event_type="fund_holding_child_cancelled")
            return None
        try:
            preflight = self._holding_input_preflight(state, child.symbol)
        except ReportInputError as exc:
            _mark_integrity_error(item, state, exc)
            self._refresh_parent_status(state)
            self._write_batch(state, event_type="fund_holding_input_integrity_failed")
            return None
        if preflight is not None:
            item["input_preflight"] = preflight
            if not preflight["can_start_analysis"]:
                _mark_preflight_blocked(item, preflight)
                self._refresh_parent_status(state)
                self._write_batch(
                    state, event_type="fund_holding_input_preflight_blocked"
                )
                return None
        item["status"] = "running"
        item["started_at"] = item.get("started_at") or utc_now_iso()
        retries = max(0, int(item.get("retry_count") or 0))
        limit = max(0, int(state.get("max_auto_retries", self.max_auto_retries)))
        self._refresh_parent_status(state)
        self._write_batch(state, event_type="fund_holding_child_started")
        return _Attempt(child, state, retries, limit)

    def _execute_attempt(self, attempt: _Attempt) -> None:
        self._assert_deployed_manifest_pins(attempt.batch)
        run_id = attempt.child.run_id
        payload = self._read_json(
            self.agent_os.run_store.load_run_paths(run_id).root / "request.json"
        )
        request = RequestEnvelope.model_validate(payload or {})
        report_inputs = self.report_input_service
        if report_inputs is not None:
            # A parent may have been revoked since preparation of the child request.
            request = report_inputs.freeze_request(request)
        seen: set[tuple[object, ...]] = set()
        while self._advance_child(attempt, request):
            detail = self.agent_os.inspect_run(run_id)
            attempt.detail = detail
            attempt.status = detail_status(detail) or "failed"
            attempt.available, attempt.gaps = self._report_state(detail)
            if attempt.available and attempt.status in _COMPLETE:
                break
            if attempt.status not in _RECOVERABLE_RUN_STATUSES:
                break
            recovery = self._recovery_decision(detail)
            if not recovery["retryable"]:
                break
            if attempt.retries >= attempt.limit:
                attempt.exhaust()
                break
            fingerprint = self._recovery_fingerprint(detail)
            if fingerprint in seen:
                break
            seen.add(fingerprint)
            attempt.retries += 1
            with self._lock:
                if not self._record_retry(attempt, recovery):
                    break

    def _advance_child(self, attempt: _Attempt, request: RequestEnvelope) -> bool:
        run_id = attempt.child.run_id
        detail = self.agent_os.inspect_run(run_id)
        mode = str(detail.get("mode") or "")
        current = detail_status(detail)
        if attempt.retries >= attempt.limit and (
            current in _RECOVERABLE_RUN_STATUSES
            or (mode == "pending" and attempt.retries > 0)
        ):
            attempt.detail = detail
            attempt.available, attempt.gaps = self._report_state(detail)
            attempt.exhaust()
            return False
        if mode == "pending":
            self.agent_os.handle_request(request, run_id=run_id)
        elif current in _RECOVERABLE_RUN_STATUSES:
            if not self._recovery_decision(detail)["retryable"]:
                attempt.detail = detail
                attempt.status = current
                attempt.available, attempt.gaps = self._report_state(detail)
                return False
            self.agent_os.resume(run_id)
        elif current != "completed":
            return False
        return True

    def _record_retry(self, attempt: _Attempt, recovery: Mapping[str, object]) -> bool:
        child = attempt.child
        attempt.batch = self._load_batch(child.batch_id)
        item = self._item(attempt.batch, symbol=child.symbol, child_run_id=child.run_id)
        if item is None or attempt.batch.get("cancel_requested"):
            return False
        item["retry_count"] = attempt.retries
        item.setdefault("retry_history", []).append(
            {
                "child_run_id": child.run_id,
                "retry_count": attempt.retries,
                "failure_reason_code": failure_reason_code(attempt.detail, recovery),
            }
        )
        self._write_batch(attempt.batch, event_type="fund_holding_child_auto_retry")
        return True

    def _reconcile_failure(self, attempt: _Attempt, exc: Exception) -> None:
        if isinstance(exc, TimeoutError):
            attempt.failure_code = "timeout"
        elif isinstance(exc, ReportInputError):
            attempt.failure_code = exc.code or type(exc).__name__
        else:
            # External execution providers may include their own failure code.
            attempt.failure_code = getattr(exc, "code", None) or type(exc).__name__
        if attempt.failure_code == "report_workflow_version_mismatch":
            content_hash = finance.report_recovery.content_hash
            manifest = self._manifest_for_state(attempt.batch)
            attempt.recovery = {
                "schema_version": "uzi-recovery-v1",
                "kind": "version_mismatch",
                "action": "restore_pinned_environment",
                "retryable": False,
                "manual_retryable": False,
                "dimensions": [],
                "stages": ["report_input"],
                "input_hash": content_hash(
                    manifest.get("workflow_pins") if manifest is not None else None
                ),
                "reason_codes": ["report_workflow_version_mismatch"],
            }
        # Synthesis can fail after the report has already been committed.
        # A rejected input must never be rescued by an old report.
        attempt.status = "failed"
        if not isinstance(exc, ReportInputError):
            try:
                attempt.detail = self.agent_os.inspect_run(attempt.child.run_id)
                complete, gaps = self._report_state(attempt.detail)
                snapshot = attempt.detail.get("snapshot")
                graph_complete = (
                    snapshot is not None and snapshot.get("status") == "completed"
                )
                if complete and (
                    graph_complete or detail_status(attempt.detail) == "completed"
                ):
                    attempt.status = "completed"
                    attempt.available = True
                    attempt.gaps = gaps
                    attempt.error = None
            except (OSError, KeyError, ValueError) as read_error:
                # Missing committed state cannot supersede the worker failure.
                record_runtime_failure("holdings.reconcile_child", read_error)
        if attempt.status == "failed":
            attempt.error = localize_runtime_error(
                exc, fallback="持仓股票报告执行失败，请稍后重试。"
            )
            attempt.gaps = ["holding_stock_report_execution_failed"]

    def _finish_child(self, attempt: _Attempt) -> None:
        current = self._current_child(attempt.child)
        if current is None:
            return
        state, item = current
        item["retry_count"] = attempt.retries
        item["recovery"] = attempt.recovery or self._recovery_decision(attempt.detail)
        item["report_available"] = attempt.available
        item["data_gap"] = list(dict.fromkeys(attempt.gaps))
        item["error"] = attempt.error
        if attempt.available and attempt.status in _COMPLETE:
            item["status"] = "completed"
            item["error"] = None
        elif attempt.status == "cancelled" or (
            state.get("cancel_requested") and not attempt.available
        ):
            item["status"] = "cancelled"
        else:
            item["status"] = "failed"
            item["failure_reason_code"] = attempt.failure_code or failure_reason_code(
                attempt.detail, item["recovery"]
            )
            item["error"] = (
                item["error"] or f"子运行以 {attempt.status} 状态结束，未生成完整报告"
            )
        item["completed_at"] = utc_now_iso()
        self._refresh_parent_status(state)
        self._write_batch(state, event_type="fund_holding_child_finished")

    def _refresh_parent_status(self, state: dict[str, Any]) -> None:
        items = list(state.get("holdings") or [])
        status_counts = Counter(str(item.get("status") or "") for item in items)
        deliverable = sum(
            1
            for item in items
            if item.get("report_available")
            and item.get("status") in _DELIVERABLE_ITEM_STATUSES
        )
        supported = sum(1 for item in items if item.get("supported"))
        counts = {
            "total": len(items),
            "supported": supported,
            "queued": status_counts.get("queued", 0),
            "running": status_counts.get("running", 0),
            "deliverable": deliverable,
            "failed": status_counts.get("failed", 0),
            "cancelled": status_counts.get("cancelled", 0),
            "unsupported": status_counts.get("unsupported", 0),
        }
        state["counts"] = counts
        gaps = list(state.get("source_data_gap") or [])
        if counts["unsupported"]:
            gaps.append("unsupported_holding_market")
        if any(item.get("status") == "completed_partial" for item in items):
            gaps.append("holding_child_report_data_gap")
        active = counts["queued"] + counts["running"]
        if active:
            state["status"] = "running"
            state["completed_at"] = None
        elif state.get("cancel_requested") and counts["cancelled"]:
            state["status"] = "completed_partial"
            gaps.append("holding_batch_cancelled")
        elif supported == 0:
            state["status"] = "completed_partial"
        elif (
            deliverable == supported
            and not gaps
            and all(
                item.get("status") == "completed"
                for item in items
                if item.get("supported")
            )
        ):
            state["status"] = "completed"
        elif deliverable > 0:
            state["status"] = "completed_partial"
            gaps.append("holding_child_reports_incomplete")
        elif counts["failed"] == supported:
            state["status"] = "failed"
            gaps.append("all_holding_stock_reports_failed")
        else:
            state["status"] = "completed_partial"
            gaps.append("holding_child_reports_incomplete")
        if state["status"] != "running":
            state["completed_at"] = state.get("completed_at") or utc_now_iso()
        state["data_gap"] = list(dict.fromkeys(gaps))

    @staticmethod
    def _item(
        state: dict[str, Any], *, symbol: str, child_run_id: str
    ) -> dict[str, Any] | None:
        return next(
            (
                item
                for item in state.get("holdings") or []
                if str(item.get("symbol") or "") == symbol
                and str(item.get("child_run_id") or "") == child_run_id
            ),
            None,
        )
