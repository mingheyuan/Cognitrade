from __future__ import annotations

import time
from collections.abc import Mapping
from concurrent.futures import Future, ThreadPoolExecutor
from datetime import UTC, date, datetime
from pathlib import Path
from threading import Event, RLock, Thread
from typing import Any, Iterable, Literal

from pydantic import ValidationError
from sqlalchemy import select
from sqlalchemy.exc import SQLAlchemyError

from domain_packs.finance_ashare.holding_reports import freeze_fund_holdings
from research_system.common import hashing
from research_system.contracts.report_jobs import (
    ManifestReference,
    ReportDayOutcome,
    ReportJobError,
    ReportJobProgress,
    ReportJobRequest,
)
from research_system.market_data.report_inputs import bundle_hashes_for_symbols
from research_system.runtime.core.id_utils import generate_ulid
from research_system.runtime.event_store import record_runtime_failure
from research_system.strategies.contracts import (
    JobStatus,
    StrategyDocumentV1,
    is_report_conditions,
    parse_strategy_document,
)
from research_system.strategies.database import StrategyDatabase
from research_system.strategies.errors import StrategyConflict, StrategyDomainError
from research_system.strategies.jobs.recovery import ChildBatch, ReportJobRecovery
from research_system.strategies.jobs.scheduler import ReportScheduler
from research_system.strategies.jobs.store import ReportJobStore
from research_system.strategies.models import (
    DailyReportNode,
    DailyReportSet,
    JobAttempt,
    OrchestrationJob,
    StrategyAssignment,
    StrategyVersion,
)
from research_system.strategies.reports.batch_runner import (
    DayResult,
    FundInput,
    PreparedDay,
    ReportBatchRunner,
    ReportDay,
    find_day_reports,
    fund_from_run,
    pinned_fund_bundle,
    runtime_scope,
)
from research_system.strategies.reports.batch_runner import (
    JobControlRequested as _JobControlRequested,
)
from research_system.strategies.reports.canonical import (
    CanonicalAnalysisStore,
    UziSource,
    canonical_completed,
    canonical_uzi_key,
    read_uzi_source,
    uzi_pin_hash,
)
from research_system.strategies.reports.effective_date import (
    report_effective_date,
    report_trading_dates,
)
from research_system.strategies.reports.price_evidence import (
    frozen_reference_price_evidence,
)
from research_system.strategies.reports.report_sets import (
    ReportSetStore,
    report_failed_symbols,
    report_pin_hash,
)
from research_system.strategies.repository import StrategyRepository
from research_system.strategies.service import OwnerScope


def _job_error(exc: Exception, as_of_date: str | None) -> ReportJobError:
    return ReportJobError(
        as_of_date=as_of_date,
        type=type(exc).__name__,
        message=str(exc),
        failure_reason_code=(
            "timeout" if isinstance(exc, TimeoutError) else getattr(exc, "code", None) or type(exc).__name__
        ),
    )


def frozen_analysis_input_hashes(manifest: dict | None, symbols: Iterable[str]) -> dict[str, str]:
    """Cache the actual fixed research input, not just its structural Bundle.

    Evidence may be appended to an unchanged snapshot before a new Manifest is
    frozen. Only the exact evidence set and projection pinned by that Manifest
    may participate in canonical stock-analysis reuse.
    """
    symbols = list(symbols)
    hashes = bundle_hashes_for_symbols(manifest, symbols)
    if not manifest:
        return hashes
    pins = dict(manifest.get("workflow_pins") or {})
    items = {str(item.get("symbol") or "").split(".")[0]: item for item in manifest.get("items") or []}
    for symbol, bundle_hash in list(hashes.items()):
        context = dict(items.get(symbol.split(".")[0], {}).get("context") or {})
        if "evidence_bindings" not in context:
            continue  # Legacy cache namespace retains its original semantics.
        payload = {
            "version": "frozen-analysis-input-v2",
            "bundle_manifest_hash": bundle_hash,
            "evidence_bindings": context["evidence_bindings"],
            "workflow_pins": pins,
        }
        hashes[symbol] = hashing.content_hash(payload)
    return hashes


class ReportOrchestrationService:
    """Persistent daily-report coordinator; threads execute work but never own state."""

    _canonical_uzi_key = staticmethod(canonical_uzi_key)
    _report_effective_date = staticmethod(report_effective_date)

    def __init__(
        self,
        database: StrategyDatabase,
        *,
        run_service,
        holding_report_service,
        workspace_root: Path,
        max_workers: int = 2,
        start_scheduler: bool = True,
        signal_engine=None,
        historical_backfill_batch_timeout_seconds: int = 6 * 60 * 60,
    ) -> None:
        self.database = database
        self.repository = StrategyRepository()
        self.run_service = run_service
        self.holding_report_service = holding_report_service
        self.workspace_root = Path(workspace_root)
        self.signal_engine = signal_engine
        if historical_backfill_batch_timeout_seconds <= 0:
            raise ValueError("historical_backfill_batch_timeout_seconds must be positive")
        self.historical_backfill_batch_timeout_seconds = int(
            historical_backfill_batch_timeout_seconds
        )
        self._worker_id = f"report-worker-{generate_ulid()}"
        self.jobs = ReportJobStore(database, self.repository, self._worker_id)
        self._heartbeat = self.jobs.heartbeat
        self.batches = ReportBatchRunner(self.jobs, holding_report_service, self.historical_backfill_batch_timeout_seconds)
        self._batch_timeout_seconds = self.batches.batch_timeout_seconds
        self._record_batch_execution_progress = self.batches.record_batch_execution_progress
        self._lock = RLock()
        self.canonical = CanonicalAnalysisStore(self.jobs, self._uzi_source, time)
        self.report_sets = ReportSetStore(database, self.repository, self.workspace_root, self._uzi_source)
        self._finalize_report_set = self.report_sets.finalize_report_set
        self._heartbeat_canonical = self.canonical.heartbeat
        self._publish_canonical_results = self.canonical.publish
        self._executor = ThreadPoolExecutor(
            max_workers=max(1, min(int(max_workers), 4)),
            thread_name_prefix="cognitrade-report-job",
        )
        self._futures: dict[str, Future] = {}
        self._active_jobs: set[str] = set()
        self.recovery = ReportJobRecovery(self.jobs, self._lock, self._active_jobs)
        self._closed = False
        self._scheduler_stop = Event()
        self.scheduler = ReportScheduler(database, self._scheduler_stop)
        self._scheduler_thread: Thread | None = None
        self._recover_stale_leases(startup=True)
        if start_scheduler:
            self._scheduler_thread = Thread(
                target=self._schedule_loop,
                name="cognitrade-strategy-scheduler",
                daemon=True,
            )
            self._scheduler_thread.start()

    def close(self) -> None:
        self._closed = True
        self._scheduler_stop.set()
        if self._scheduler_thread is not None:
            self._scheduler_thread.join(timeout=2.0)
        self._executor.shutdown(wait=False, cancel_futures=False)

    def estimate(
        self,
        scope: OwnerScope,
        *,
        assignment_id: str,
        strategy_version_id: str | None = None,
        start_date: date,
        end_date: date,
        source_run_id: str | None = None,
        fund_bundle_id: str | None = None,
    ) -> dict[str, Any]:
        dates = report_trading_dates(start_date, end_date)
        if fund_bundle_id and start_date != end_date:
            raise StrategyDomainError("fund_bundle_single_date_required", "指定基金 Bundle 仅支持单日任务")
        if len(dates) > 60:
            raise StrategyDomainError("backfill_range_too_large", "单个补跑任务最多 60 个交易日")
        with self.database.session() as session:
            assignment, version, document = self._assignment_contract(
                session,
                scope,
                assignment_id,
                strategy_version_id=strategy_version_id,
            )
        symbols: list[str] = []
        source_available = False
        bundle_available = False
        input_error = None
        has_bundle_boundary = bool(getattr(self.holding_report_service, "_has_fund_report_lineage", lambda: False)())
        resolve_fund_input = getattr(self.holding_report_service, "resolve_fund_input", None)
        if callable(resolve_fund_input):
            try:
                resolved = resolve_fund_input(
                    fund_code=assignment.fund_code,
                    as_of_date=start_date,
                    fund_bundle_id=fund_bundle_id,
                    **runtime_scope(scope),
                )
                if resolved is not None:
                    symbols = [str(row["symbol"]) for row in resolved["frozen"]["holdings"]]
                    bundle_available = True
                    fund_bundle_id = str(resolved["frozen"].get("fund_bundle_id") or fund_bundle_id or "") or None
            except ValueError as exc:
                if fund_bundle_id:
                    raise
                input_error = str(exc)
        if source_run_id and not bundle_available and not has_bundle_boundary:
            try:
                artifacts = self._run_artifacts(source_run_id, scope, artifact_type="fund_snapshot")
                frozen = freeze_fund_holdings(
                    artifacts,
                    fund_code=assignment.fund_code,
                    top_n=document.report_inputs.top_n,
                )
                symbols = [
                    str(row["symbol"])
                    for row in frozen["holdings"]
                    if bool(row.get("supported"))
                ]
                source_available = True
            except (OSError, ValueError, SQLAlchemyError) as exc:
                # Estimates still report the size of an unavailable source.
                record_runtime_failure("reports.estimate_source", exc)
        if not symbols:
            symbols = [f"unknown-{index + 1}" for index in range(document.report_inputs.top_n)]
        pin_hash = uzi_pin_hash(document)
        hits = 0
        if source_available:
            with self.database.session() as session:
                for as_of in dates:
                    for symbol in symbols:
                        canonical = self._canonical_uzi_key(symbol, as_of, pin_hash)
                        if canonical_completed(session, scope, canonical):
                            hits += 1
        total = len(symbols) * len(dates)
        return {
            "assignment_id": assignment_id,
            "fund_code": assignment.fund_code,
            "strategy_version_id": version.id,
            "start_date": start_date,
            "end_date": end_date,
            "trading_day_count": len(dates),
            "fund_report_count": len(dates),
            "unique_stock_analysis_upper_bound": total,
            "cache_hit_count": hits,
            "model_call_upper_bound": max(0, total - hits),
            "source_run_available": source_available,
            "fund_bundle_available": bundle_available,
            "fund_bundle_id": fund_bundle_id,
            "input_preflight_error": input_error,
            "point_in_time_policy": "unverified evidence is blocked, never replaced by current data",
        }

    def create_job(
        self,
        scope: OwnerScope,
        *,
        assignment_id: str,
        strategy_version_id: str | None = None,
        start_date: date,
        end_date: date,
        source_run_id: str | None = None,
        fund_bundle_id: str | None = None,
        effective_date_policy: Literal["live_cutoff", "backfill_next_trading_day"] = "live_cutoff",
        manual: bool = True,
        force_new: bool = False,
    ) -> dict[str, Any]:
        if effective_date_policy not in {"live_cutoff", "backfill_next_trading_day"}:
            raise StrategyDomainError("invalid_effective_date_policy", "不支持的报告生效日期策略")
        dates = report_trading_dates(start_date, end_date)
        if fund_bundle_id and start_date != end_date:
            raise StrategyDomainError("fund_bundle_single_date_required", "指定基金 Bundle 仅支持单日任务")
        if not dates:
            raise StrategyDomainError("no_trading_days", "日期区间内没有交易日")
        if len(dates) > 60:
            raise StrategyDomainError("backfill_range_too_large", "单个补跑任务最多 60 个交易日")
        with self.database.session() as session:
            assignment, version, document = self._assignment_contract(
                session,
                scope,
                assignment_id,
                strategy_version_id=strategy_version_id,
            )
            # A disabled Assignment must not schedule fresh production reports.  A
            # manual, explicitly versioned job is also the backtest signal
            # materialization path: it may reuse finalized reports without
            # reactivating scheduling or paper execution.
            if (
                (not assignment.enabled or assignment.paused)
                and (not manual or strategy_version_id is None)
            ):
                raise StrategyConflict("assignment_not_active", "Assignment 已禁用或暂停")
            key_payload = {
                "tenant_id": scope.tenant_id,
                "user_id": scope.user_id,
                "assignment_id": assignment.id,
                "version_id": version.id,
                "start_date": start_date.isoformat(),
                "end_date": end_date.isoformat(),
                "source_run_id": source_run_id,
                "fund_bundle_id": fund_bundle_id,
                "effective_date_policy": effective_date_policy,
                "manual": manual,
            }
            idempotency_key = f"daily-report:{hashing.content_hash(key_payload)}"
            if force_new:
                idempotency_key += f":{generate_ulid()}"
            existing = session.scalar(
                select(OrchestrationJob).where(
                    OrchestrationJob.idempotency_key == idempotency_key
                )
            )
            if existing is not None:
                return self.jobs.job_payload(session, existing)
            request = ReportJobRequest(
                assignment_id=assignment.id,
                strategy_version_id=version.id,
                strategy_content_hash=version.content_hash,
                fund_code=assignment.fund_code,
                fund_name=assignment.fund_name,
                start_date=start_date.isoformat(),
                end_date=end_date.isoformat(),
                dates=[value.isoformat() for value in dates],
                source_run_id=source_run_id,
                fund_bundle_id=fund_bundle_id,
                effective_date_policy=effective_date_policy,
                manual=manual,
                top_n=document.report_inputs.top_n,
                research_profile=document.report_inputs.research_profile,
                pin_set_hash=report_pin_hash(document),
            )
            progress = ReportJobProgress(
                total=len(dates),
                completed=0,
                failed=0,
                current_date=None,
                report_set_ids=[],
                batches={},
                report_outcomes={},
                errors=[],
            )
            job = OrchestrationJob(
                tenant_id=scope.tenant_id,
                user_id=scope.user_id,
                job_type="daily_report" if len(dates) == 1 else "historical_backfill",
                status=JobStatus.QUEUED.value,
                idempotency_key=idempotency_key,
                request_json=request.to_db(),
                progress_json=progress.to_db(),
            )
            session.add(job)
            session.flush()
            attempt = JobAttempt(
                job_id=job.id,
                attempt_number=1,
                selected_nodes_json=[],
                status=JobStatus.QUEUED.value,
            )
            session.add(attempt)
            session.flush()
            payload = self.jobs.serialize_job(session, job, request, progress)
        self._submit(job.id, attempt.id)
        return payload

    def get_job(self, scope: OwnerScope, job_id: str) -> dict[str, Any]:
        with self.database.session() as session:
            job = self.jobs.require_job(session, scope, job_id)
            return self.jobs.job_payload(session, job)

    def list_jobs(
        self,
        scope: OwnerScope,
        *,
        limit: int = 50,
    ) -> dict[str, Any]:
        with self.database.session() as session:
            rows = list(
                session.scalars(
                    select(OrchestrationJob)
                    .where(
                        OrchestrationJob.tenant_id == scope.tenant_id,
                        OrchestrationJob.user_id == scope.user_id,
                    )
                    .order_by(OrchestrationJob.created_at.desc())
                    .limit(min(max(limit, 1), 200))
                )
            )
            return {"jobs": [self.jobs.job_payload(session, row) for row in rows]}

    def pause(self, scope: OwnerScope, job_id: str) -> dict[str, Any]:
        with self.database.session() as session:
            job = self.jobs.require_job(session, scope, job_id)
            if job.status not in {JobStatus.QUEUED.value, JobStatus.RUNNING.value}:
                raise StrategyConflict("job_not_pausable", "当前任务状态不能暂停")
            job.pause_requested = True
            return self.jobs.job_payload(session, job)

    def resume(self, scope: OwnerScope, job_id: str) -> dict[str, Any]:
        with self.database.session() as session:
            job = self.jobs.require_job(session, scope, job_id)
            if job.status != JobStatus.PAUSED.value:
                raise StrategyConflict("job_not_paused", "任务当前不是暂停状态")
            job.pause_requested = False
            job.status = JobStatus.QUEUED.value
            job.error_summary = None
            job.completed_at = None
            request = ReportJobRequest.from_db(job.request_json)
            progress = ReportJobProgress.from_db(job.progress_json)
            attempt = self.jobs.new_attempt(session, job, progress, selected_nodes=[])
            payload = self.jobs.serialize_job(session, job, request, progress)
        self._submit(job.id, attempt.id)
        return payload

    def retry(
        self, scope: OwnerScope, job_id: str, *, symbols: Iterable[str] | None = None,
        full_rerun: bool = False, confirmed: bool = False, refresh_inputs: bool = False,
    ) -> dict[str, Any]:
        # Input preparation can take longer than a normal retry. Serialize
        # local clicks so a second request cannot replace the queued reference.
        with self._lock:
            return self._retry_locked(scope, job_id, symbols=symbols, full_rerun=full_rerun,
                                      confirmed=confirmed, refresh_inputs=refresh_inputs)

    def _retry_locked(
        self,
        scope: OwnerScope,
        job_id: str,
        *,
        symbols: Iterable[str] | None = None,
        full_rerun: bool = False,
        confirmed: bool = False,
        refresh_inputs: bool = False,
    ) -> dict[str, Any]:
        selected = (
            list(dict.fromkeys(value.strip() for value in symbols if value.strip()))
            if symbols is not None else []
        )
        if full_rerun and not confirmed:
            raise StrategyDomainError(
                "full_rerun_confirmation_required",
                "完整重跑需要明确确认",
                status_code=409,
            )
        if refresh_inputs and (not confirmed or full_rerun):
            raise StrategyConflict("input_revision_confirmation_required", "输入修订需要明确确认，不能与完整重跑同时请求")
        with self.database.session() as session:
            job = self.jobs.require_job(session, scope, job_id)
            if job.status in {JobStatus.QUEUED.value, JobStatus.RUNNING.value}:
                raise StrategyConflict("job_still_running", "任务仍在执行，不能同时重试")
            progress = ReportJobProgress.from_db(job.progress_json)
            if not full_rerun and not selected:
                selected = progress.failed_symbols
            if not full_rerun and not selected:
                raise StrategyConflict("no_failed_nodes", "没有可重试的失败节点")
            request = ReportJobRequest.from_db(job.request_json)
            # Resolve before queueing and persist only immutable references.
            # Resuming this attempt cannot select a newer Bundle again.
            input_revisions: dict[str, ManifestReference] = {}
            if refresh_inputs:
                revise = getattr(self.holding_report_service, "revise_report_inputs", None)
                if not callable(revise):
                    raise StrategyConflict("report_input_revision_unsupported", "当前报告服务不支持输入修订")
                from research_system.market_data.report_inputs import ReportInputError
                for day in request.dates:
                    batch_id = progress.batches.get(day)
                    if not batch_id:
                        raise StrategyConflict("report_manifest_missing", f"{day} 没有可修订的原报告输入")
                    try:
                        input_revisions[day] = ManifestReference.model_validate(
                            revise(batch_id, symbols=selected, **runtime_scope(scope))
                        )
                    except ReportInputError as exc:
                        raise StrategyConflict(exc.code, str(exc)) from exc
            request.retry = True
            request.retry_symbols = selected
            request.full_rerun = full_rerun
            request.refresh_inputs = refresh_inputs
            request.input_revisions = input_revisions
            request.retry_requested_at = datetime.now(UTC).isoformat()
            job.request_json = request.to_db()
            job.pause_requested = False
            job.cancel_requested = False
            job.status = JobStatus.QUEUED.value
            job.error_summary = None
            job.completed_at = None
            attempt = self.jobs.new_attempt(session, job, progress, selected_nodes=selected)
            payload = self.jobs.serialize_job(session, job, request, progress)
        self._submit(job.id, attempt.id)
        return payload

    def repair_plan(self, scope: OwnerScope, job_id: str) -> dict[str, Any]:
        from zoneinfo import ZoneInfo

        from research_system.market_data.report_repairs import report_repair_plan

        with self.database.session() as session:
            job = self.jobs.require_job(session, scope, job_id)
            ids = ReportJobProgress.from_db(job.progress_json).report_set_ids
            reports = list(session.scalars(select(DailyReportSet).where(
                DailyReportSet.id.in_(ids), DailyReportSet.tenant_id == scope.tenant_id,
                DailyReportSet.user_id == scope.user_id,
            ).order_by(DailyReportSet.revision.desc())))
            seen, plans = set(), []
            for report in reports:
                if report.as_of_date in seen:
                    continue
                seen.add(report.as_of_date)
                nodes = list(session.scalars(select(DailyReportNode).where(
                    DailyReportNode.report_set_id == report.id,
                    DailyReportNode.node_type == "holding_uzi",
                )))
                for node in nodes:
                    plan = report_repair_plan(node.source_json, symbol=node.subject_code,
                                              as_of=report.as_of_date,
                                              today=datetime.now(ZoneInfo("Asia/Shanghai")).date())
                    if plan["recovery"]["kind"] != "complete":
                        plans.append({"report_set_id": report.id, "run_id": node.run_id, **plan})
            return {"schema_version": "report-repair-plan-v1", "job_id": job.id,
                    "automatic_collection": False, "job_status": job.status, "items": plans}

    def list_report_sets(
        self,
        scope: OwnerScope,
        *,
        fund_code: str | None = None,
        as_of_date: date | None = None,
    ) -> dict[str, Any]:
        with self.database.session() as session:
            rows = self.repository.list_report_sets(
                session,
                tenant_id=scope.tenant_id,
                user_id=scope.user_id,
                fund_code=fund_code,
                as_of_date=as_of_date,
            )
            return {"report_sets": [self.report_sets.report_payload(session, row) for row in rows]}

    def get_report_set(self, scope: OwnerScope, report_set_id: str) -> dict[str, Any]:
        with self.database.session() as session:
            row = self.repository.get_report_set(
                session,
                report_set_id,
                tenant_id=scope.tenant_id,
                user_id=scope.user_id,
            )
            if row is None:
                raise StrategyDomainError("daily_report_set_not_found", "未找到日报版本", status_code=404)
            return self.report_sets.report_payload(session, row, detail=True)

    def run_due_schedules(self, *, now: datetime | None = None) -> list[str]:
        return self.scheduler.run_due_schedules(now, self.create_job)

    def _submit(self, job_id: str, attempt_id: str) -> None:
        if self._closed:
            return
        with self._lock:
            active = self._futures.get(job_id)
            if active is not None and not active.done():
                active.add_done_callback(
                    lambda _future, current_job=job_id, current_attempt=attempt_id: self._submit(
                        current_job,
                        current_attempt,
                    )
                )
                return
            future = self._executor.submit(self._execute_job, job_id, attempt_id)
            self._futures[job_id] = future
            future.add_done_callback(
                lambda current, key=job_id: self._forget(key, current)
            )

    def _forget(self, job_id: str, future: Future) -> None:
        with self._lock:
            if self._futures.get(job_id) is future:
                self._futures.pop(job_id, None)

    def _execute_job(self, job_id: str, attempt_id: str) -> None:
        with self._lock:
            self._active_jobs.add(job_id)
        try:
            claimed = self.jobs.claim_job(job_id, attempt_id)
            if claimed is None:
                return
            request, progress = claimed
            dates = [date.fromisoformat(value) for value in request.dates]
            failed = 0
            report_ids = progress.report_set_ids
            batches = progress.batches
            report_outcomes = progress.report_outcomes
            attempted_dates = {value.isoformat() for value in dates}
            # A prior day with a persisted final outcome already has its signal.
            settled_dates = {
                day for day, outcome in progress.report_outcomes.items()
                if day in attempted_dates and not request.retry and outcome.status == "final"
            }
            completed = len(settled_dates)
            # Errors belong to a date attempt, not to the lifetime of the job.
            # A successful retry/resume must not keep an old timeout visible or
            # use it as the new attempt's error_summary.
            errors = [
                row for row in progress.errors
                if row.as_of_date and row.as_of_date not in attempted_dates
            ]
            failed_symbols: set[str] = set()
            retry_symbols = set(request.retry_symbols) if request.retry_symbols is not None else set()
            if request.retry and not request.full_rerun:
                failed_symbols.update(progress.failed_symbols)
            with self.database.session() as session:
                job = session.get(OrchestrationJob, job_id)
                if job is None:
                    return
                current_progress = ReportJobProgress.from_db(job.progress_json)
                current_progress.total = len(dates)
                current_progress.completed = completed
                current_progress.failed = 0
                current_progress.errors = errors
                current_progress.failed_symbols = sorted(failed_symbols)
                job.progress_json = current_progress.to_db()
            for as_of in dates:
                if as_of.isoformat() in settled_dates:
                    continue
                control = self._heartbeat(job_id)
                if control != JobStatus.RUNNING.value:
                    raise _JobControlRequested(control)
                with self.database.session() as session:
                    job = session.get(OrchestrationJob, job_id)
                    if job is None:
                        return
                    current_progress = ReportJobProgress.from_db(job.progress_json)
                    current_progress.current_date = as_of.isoformat()
                    job.progress_json = current_progress.to_db()
                try:
                    result = self._process_date(
                        job_id=job_id,
                        request=request,
                        as_of=as_of,
                        previous_batch_id=batches.get(as_of.isoformat()),
                    )
                    report_id = result.report_set_id
                    if report_id not in report_ids:
                        report_ids.append(report_id)
                    if result.batch_id:
                        batches[as_of.isoformat()] = result.batch_id
                    report_outcomes[as_of.isoformat()] = ReportDayOutcome(
                        report_set_id=report_id,
                        status=result.report_status,
                        coverage=float(result.report_coverage),
                    )
                    if request.retry:
                        failed_symbols.difference_update(retry_symbols)
                    failed_symbols.update(result.failed_symbols)
                    completed += 1
                except _JobControlRequested:
                    raise
                except Exception as exc:  # noqa: BLE001 - Each trading date has a separate outcome in a recoverable job.
                    record_runtime_failure("reports.daily_task", exc)
                    failed += 1
                    errors.append(_job_error(exc, as_of.isoformat()))
                with self.database.session() as session:
                    job = session.get(OrchestrationJob, job_id)
                    if job is not None:
                        current = ReportJobProgress.from_db(job.progress_json)
                        batches.update(current.batches)
                        report_ids = list(dict.fromkeys([*current.report_set_ids, *report_ids]))
                        current.total = len(dates)
                        current.completed = completed
                        current.failed = failed
                        current.current_date = as_of.isoformat()
                        current.report_set_ids = report_ids
                        current.batches = batches
                        current.report_outcomes = report_outcomes
                        current.complete_report_days = sum(row.status == "final" for row in report_outcomes.values())
                        current.partial_report_days = sum(row.status == "final_partial" for row in report_outcomes.values())
                        current.blocked_report_days = sum(row.status == "blocked" for row in report_outcomes.values())
                        current.errors = errors
                        current.failed_symbols = sorted(failed_symbols)
                        job.progress_json = current.to_db()
            with self.database.session() as session:
                job = session.get(OrchestrationJob, job_id)
                attempt = session.get(JobAttempt, attempt_id)
                if job is None or attempt is None:
                    return
                if failed == 0 and not failed_symbols:
                    job.status = JobStatus.COMPLETED.value
                elif completed or failed_symbols:
                    job.status = JobStatus.COMPLETED_PARTIAL.value
                else:
                    job.status = JobStatus.FAILED.value
                job.completed_at = datetime.now(UTC)
                job.error_summary = errors[-1].message if errors else None
                attempt.status = job.status
                attempt.error_summary = job.error_summary
                attempt.artifact_refs_json = [
                    {"type": "daily_report_set", "id": report_id}
                    for report_id in report_ids
                ]
                attempt.completed_at = datetime.now(UTC)
                job.lease_owner = None
                job.lease_until = None
        except _JobControlRequested as control:
            self.jobs.settle_control_request(job_id, attempt_id, control.status)
        except Exception as exc:  # noqa: BLE001 - The worker must persist the failure and release the job lease.
            record_runtime_failure("reports.job", exc)
            with self.database.session() as session:
                job = session.get(OrchestrationJob, job_id)
                attempt = session.get(JobAttempt, attempt_id)
                if job is not None:
                    job.status = JobStatus.FAILED.value
                    job.error_summary = str(exc)
                    try:
                        progress = ReportJobProgress.from_db(job.progress_json)
                    except ValidationError as invalid:
                        # Keep the malformed document intact while releasing the failed worker's lease.
                        record_runtime_failure("reports.invalid_progress", invalid)
                    else:
                        progress.errors = [*progress.errors, _job_error(exc, progress.current_date)]
                        job.progress_json = progress.to_db()
                    job.completed_at = datetime.now(UTC)
                    job.lease_owner = None
                    job.lease_until = None
                if attempt is not None:
                    attempt.status = JobStatus.FAILED.value
                    attempt.error_summary = str(exc)
                    attempt.completed_at = datetime.now(UTC)
        finally:
            with self._lock:
                self._active_jobs.discard(job_id)

    def _process_date(
        self,
        *,
        job_id: str,
        request: ReportJobRequest,
        as_of: date,
        previous_batch_id: str | None,
    ) -> DayResult:
        return self.batches.run_day(
            job_id=job_id, request=request, as_of=as_of, previous_batch_id=previous_batch_id,
            prepare=self._prepare_day, reserve=self.canonical.reserve_day, publish=self.canonical.publish_day,
            wait=self._wait_batch, record=self._record_batch_execution_progress, finalize=self._finish_day,
        )

    def _prepare_day(
        self, job_id: str, request: ReportJobRequest, as_of: date, previous_batch_id: str | None,
    ) -> PreparedDay | DayResult:
        scope = self.jobs.job_scope(job_id)
        version_id = (request.strategy_version_id.strip() or None) if request.strategy_version_id is not None else None
        has_bundle_boundary = bool(
            getattr(self.holding_report_service, "_has_fund_report_lineage", lambda: False)()
        )
        with self.database.session() as session:
            assignment, version, document = self._assignment_contract(
                session, scope, request.assignment_id, strategy_version_id=version_id,
            )
            pin_hash = report_pin_hash(document)
            uzi_hash = uzi_pin_hash(document)
            existing, building = find_day_reports(session, scope, assignment.fund_code, as_of, pin_hash)
            if existing is not None and not request.retry and not has_bundle_boundary and not previous_batch_id:
                self._recompute_signal(scope, assignment.id, existing.id, strategy_version_id=version.id)
                return DayResult(
                    existing.id, None, report_failed_symbols(session, existing.id),
                    existing.status, existing.coverage,
                )
            if has_bundle_boundary and building is not None:
                job = session.get(OrchestrationJob, job_id)
                if job is None or building.id not in ReportJobProgress.from_db(job.progress_json).report_set_ids:
                    building = None
            source_run_id = (request.source_run_id.strip() or None) if request.source_run_id is not None else None
            day = ReportDay(
                job_id, request, as_of, scope, assignment, version, document, pin_hash, uzi_hash,
                building.id if building is not None else None,
                building.source_run_id if building is not None and building.source_run_id else source_run_id,
                None if request.full_rerun else previous_batch_id,
            )
        bundle_id = pinned_fund_bundle(request, as_of)
        fund: FundInput | None
        if has_bundle_boundary:
            fund = self.batches.resolve_bundle(day, bundle_id)
        else:
            fund = fund_from_run(day, bundle_id, self.run_service, self._run_artifacts, freeze_fund_holdings)
        if fund is None:
            blocked_id = self.report_sets.create_blocked_report(
                scope, assignment=assignment, version=version, as_of=as_of,
                reason="point_in_time_fund_report_unavailable", pin_hash=pin_hash,
                effective_date_policy=request.effective_date_policy,
            )
            return self._blocked_day(day, blocked_id)
        report_id = self.batches.open_day(day, fund, self.report_sets.begin_report_set)
        if not fund.verified:
            self.report_sets.mark_blocked(report_id, reason="point_in_time_unverified")
            return self._blocked_day(day, report_id)
        self.batches.record_inflight_batch(job_id, as_of, report_id, None)
        symbols = [row["symbol"] for row in fund.frozen["holdings"] if row["supported"]]
        manifest = self._report_manifest(day, fund, symbols)
        return PreparedDay(day, fund, report_id, manifest, frozen_analysis_input_hashes(manifest, symbols))

    def _blocked_day(self, day: ReportDay, report_id: str) -> DayResult:
        self._recompute_or_carry(
            day.scope, assignment_id=day.assignment.id, report_set_id=report_id,
            as_of=day.as_of, strategy_version_id=day.version.id,
        )
        return self.batches.day_result(report_id, None, [])

    def _report_manifest(
        self, day: ReportDay, fund: FundInput, supported_holding_symbols: list[str],
    ) -> dict[str, Any] | None:
        assignment, document = day.assignment, day.document
        request, scope, as_of, previous_batch_id = day.request, day.scope, day.as_of, day.previous_batch_id
        report_manifest = None
        revision = request.input_revisions.get(as_of.isoformat())
        if revision is not None:
            report_manifest = self.holding_report_service.load_revised_report_inputs(
                revision.model_dump(exclude_unset=True), fund_code=assignment.fund_code,
                symbols=supported_holding_symbols,
                **runtime_scope(scope),
            )
        load_frozen_manifest = getattr(
            self.holding_report_service,
            "frozen_report_manifest",
            None,
        )
        # A node-level retry must stay bound to the original immutable
        # manifest.  A confirmed full rerun has different semantics: resolve
        # and freeze the newest eligible Bundles, otherwise repaired market
        # data can never enter the replacement report and the rerun merely
        # repeats the old failure forever.
        if (
            previous_batch_id
            and report_manifest is None
            and callable(load_frozen_manifest)
        ):
            report_manifest = load_frozen_manifest(
                previous_batch_id,
                **runtime_scope(scope),
            )
        freeze_report_inputs = getattr(self.holding_report_service, "freeze_report_inputs", None)
        if not previous_batch_id and report_manifest is None and callable(freeze_report_inputs):
            report_manifest = freeze_report_inputs(
                supported_holding_symbols,
                as_of_date=as_of,
                profile=document.report_inputs.research_profile,
                pin_set_hash=day.uzi_pin_hash,
                **runtime_scope(scope),
                context={
                    "orchestration_job_id": day.job_id,
                    "assignment_id": assignment.id,
                    "fund_code": assignment.fund_code,
                    "source_run_id": fund.source_run_id,
                    "fund_bundle_id": fund.bundle_id,
                    "holdings": list(fund.frozen["holdings"]),
                    "published_workflow_pins": ({
                        "workflow_commit": document.pins.uzi_source_commit,
                        "skill_version": document.pins.uzi_methodology_version,
                        "model_id": document.pins.model_id,
                        "model_parameters": document.pins.model_parameters,
                        "prompt_hash": document.pins.prompt_hash,
                    } if is_report_conditions(document) else {}),
                },
            )
        return report_manifest

    def _finish_day(self, prepared: PreparedDay, batch: ChildBatch) -> list[str]:
        day = prepared.day
        failed_symbols = self._finalize_report_set(
            day.scope, report_set_id=prepared.report_set_id, batch=batch,
            frozen=prepared.fund.frozen, pin_hash=day.uzi_pin_hash, as_of=day.as_of,
            manifest_hashes=prepared.hashes, report_manifest=prepared.manifest,
        )
        self._recompute_signal(day.scope, day.assignment.id, prepared.report_set_id, strategy_version_id=day.version.id)
        return failed_symbols

    def _uzi_source(
        self, scope: OwnerScope, item: Mapping[str, Any], *, previous: DailyReportNode | None,
        report_manifest: dict[str, Any] | None = None,
    ) -> UziSource:
        return read_uzi_source(
            self._run_artifacts, frozen_reference_price_evidence, scope, item,
            previous=previous, report_manifest=report_manifest,
        )

    def _wait_batch(
        self,
        batch_id: str,
        scope: OwnerScope,
        *,
        job_id: str,
        canonical_keys: set[str] | None = None,
        timeout_seconds: int | None = None,
    ) -> ChildBatch:
        return self.batches.wait_batch(
            batch_id, scope, job_id=job_id, canonical_keys=canonical_keys, timeout_seconds=timeout_seconds,
            heartbeat=self._heartbeat, refresh_keys=self._heartbeat_canonical, record=self._record_batch_execution_progress,
        )

    def _run_artifacts(
        self,
        run_id: str,
        scope: OwnerScope,
        *,
        artifact_type: str | None = None,
    ) -> list[dict[str, Any]]:
        payload = self.run_service.artifacts(
            run_id,
            artifact_type=artifact_type,
            status="active",
            **runtime_scope(scope),
        )
        return [dict(row) for row in payload.get("artifacts") or [] if isinstance(row, dict)]

    def _recompute_signal(
        self,
        scope: OwnerScope,
        assignment_id: str,
        report_set_id: str,
        *,
        strategy_version_id: str | None = None,
    ) -> None:
        if self.signal_engine is None:
            return
        self.signal_engine.recompute(
            scope,
            assignment_id=assignment_id,
            report_set_id=report_set_id,
            strategy_version_id=strategy_version_id,
        )

    def _recompute_or_carry(
        self,
        scope: OwnerScope,
        *,
        assignment_id: str,
        report_set_id: str,
        as_of: date,
        strategy_version_id: str | None = None,
    ) -> None:
        if self.signal_engine is None:
            return
        try:
            self.signal_engine.carry_forward(
                scope,
                assignment_id=assignment_id,
                as_of_date=as_of,
                strategy_version_id=strategy_version_id,
            )
        except StrategyConflict:
            self._recompute_signal(
                scope,
                assignment_id,
                report_set_id,
                strategy_version_id=strategy_version_id,
            )

    def _assignment_contract(
        self,
        session,
        scope: OwnerScope,
        assignment_id: str,
        *,
        strategy_version_id: str | None = None,
    ) -> tuple[StrategyAssignment, StrategyVersion, StrategyDocumentV1]:
        assignment = self.repository.get_assignment(
            session,
            assignment_id,
            tenant_id=scope.tenant_id,
            user_id=scope.user_id,
        )
        if assignment is None:
            raise StrategyDomainError("assignment_not_found", "未找到 Assignment", status_code=404)
        version = session.get(
            StrategyVersion,
            strategy_version_id or assignment.active_version_id,
        )
        if version is None:
            raise StrategyDomainError("strategy_version_not_found", "Assignment 策略版本不存在", status_code=409)
        if version.strategy_id != assignment.strategy_id:
            raise StrategyConflict(
                "assignment_strategy_version_mismatch",
                "所选策略版本不属于当前 Assignment 的策略",
            )
        return assignment, version, parse_strategy_document(version.document_json)

    def _recover_stale_leases(self, *, startup: bool = False) -> None:
        for job_id, attempt_id in self.recovery.requeue_interrupted_jobs(startup=startup):
            self._submit(job_id, attempt_id)

    def _schedule_loop(self) -> None:
        self.scheduler.run_loop(self._recover_stale_leases, self.run_due_schedules)


__all__ = ["ReportOrchestrationService"]
