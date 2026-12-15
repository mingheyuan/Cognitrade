"""Execute leased report attempts and checkpoint each trading date independently."""

from __future__ import annotations

from collections.abc import Callable
from concurrent.futures import Future, ThreadPoolExecutor
from dataclasses import dataclass
from datetime import date
from threading import RLock
from typing import Protocol, runtime_checkable

from pydantic import ValidationError

from research_system.common.timeutil import utc_now
from research_system.contracts.report_jobs import (
    ReportDayOutcome,
    ReportJobError,
    ReportJobProgress,
    ReportJobRequest,
)
from research_system.runtime.event_store import record_runtime_failure
from research_system.strategies.contracts import JobStatus
from research_system.strategies.errors import StrategyConflict
from research_system.strategies.jobs.store import ReportJobStore
from research_system.strategies.models import JobAttempt, OrchestrationJob
from research_system.strategies.reports.batch_runner import (
    DayResult,
    JobControlRequested,
)
from research_system.strategies.service import OwnerScope


@runtime_checkable
class CodedFailure(Protocol):
    @property
    def code(self) -> str | None: ...


def parse_job_error(exc: Exception, as_of_date: str | None) -> ReportJobError:
    reason = type(exc).__name__
    if isinstance(exc, TimeoutError):
        reason = "timeout"
    elif isinstance(exc, CodedFailure):
        reason = exc.code or reason
    return ReportJobError(
        as_of_date=as_of_date, type=type(exc).__name__, message=str(exc), failure_reason_code=reason
    )


class SignalEngine(Protocol):
    def recompute(
        self,
        scope: OwnerScope,
        *,
        assignment_id: str,
        report_set_id: str,
        strategy_version_id: str,
    ) -> object: ...

    def carry_forward(
        self,
        scope: OwnerScope,
        *,
        assignment_id: str,
        as_of_date: date,
        strategy_version_id: str,
    ) -> object: ...


def recompute_signal(
    engine: SignalEngine | None,
    scope: OwnerScope,
    assignment_id: str,
    report_set_id: str,
    *,
    strategy_version_id: str,
) -> None:
    if engine is not None:
        engine.recompute(
            scope,
            assignment_id=assignment_id,
            report_set_id=report_set_id,
            strategy_version_id=strategy_version_id,
        )


def carry_or_recompute(
    engine: SignalEngine | None,
    scope: OwnerScope,
    *,
    assignment_id: str,
    report_set_id: str,
    as_of: date,
    strategy_version_id: str,
) -> None:
    if engine is None:
        return
    try:
        engine.carry_forward(
            scope,
            assignment_id=assignment_id,
            as_of_date=as_of,
            strategy_version_id=strategy_version_id,
        )
    except StrategyConflict:
        engine.recompute(
            scope,
            assignment_id=assignment_id,
            report_set_id=report_set_id,
            strategy_version_id=strategy_version_id,
        )


@dataclass(slots=True)
class ReportAttempt:
    request: ReportJobRequest
    dates: list[date]
    settled: set[str]
    report_ids: list[str]
    batches: dict[str, str]
    outcomes: dict[str, ReportDayOutcome]
    errors: list[ReportJobError]
    failed_symbols: set[str]
    completed: int
    failed: int

    @classmethod
    def start(cls, request: ReportJobRequest, progress: ReportJobProgress) -> ReportAttempt:
        dates = [date.fromisoformat(value) for value in request.dates]
        attempted = {value.isoformat() for value in dates}
        # A persisted final report already has its signal. Explicit retries rerun it.
        settled = {
            day
            for day, outcome in progress.report_outcomes.items()
            if day in attempted and not request.retry and outcome.status == "final"
        }
        # Retain unrelated failures, but retire old errors for this attempt's dates.
        errors = [row for row in progress.errors if row.as_of_date and row.as_of_date not in attempted]
        failures = set(progress.failed_symbols) if request.retry and not request.full_rerun else set()
        return cls(
            request,
            dates,
            settled,
            progress.report_set_ids,
            progress.batches,
            progress.report_outcomes,
            errors,
            failures,
            len(settled),
            0,
        )

    def record_day(self, day: str, result: DayResult) -> None:
        if result.report_set_id not in self.report_ids:
            self.report_ids.append(result.report_set_id)
        if result.batch_id:
            self.batches[day] = result.batch_id
        self.outcomes[day] = ReportDayOutcome(
            report_set_id=result.report_set_id,
            status=result.report_status,
            coverage=float(result.report_coverage),
        )
        if self.request.retry and self.request.retry_symbols is not None:
            self.failed_symbols.difference_update(self.request.retry_symbols)
        self.failed_symbols.update(result.failed_symbols)
        self.completed += 1

    def update_counts(self, progress: ReportJobProgress) -> None:
        progress.total = len(self.dates)
        progress.completed = self.completed
        progress.failed = self.failed
        progress.errors = self.errors
        progress.failed_symbols = sorted(self.failed_symbols)

    def merge_day(self, day: str, current: ReportJobProgress) -> None:
        # An inflight child may have persisted its batch before the parent checkpoints.
        self.batches.update(current.batches)
        self.report_ids = list(dict.fromkeys([*current.report_set_ids, *self.report_ids]))
        self.update_counts(current)
        current.current_date = day
        current.report_set_ids = self.report_ids
        current.batches = self.batches
        current.report_outcomes = self.outcomes
        current.complete_report_days = sum(row.status == "final" for row in self.outcomes.values())
        current.partial_report_days = sum(row.status == "final_partial" for row in self.outcomes.values())
        current.blocked_report_days = sum(row.status == "blocked" for row in self.outcomes.values())

    def final_status(self) -> str:
        if self.failed == 0 and not self.failed_symbols:
            return JobStatus.COMPLETED.value
        if self.completed or self.failed_symbols:
            return JobStatus.COMPLETED_PARTIAL.value
        return JobStatus.FAILED.value


class ReportJobWorker:
    def __init__(
        self,
        store: ReportJobStore,
        lock: RLock,
        max_workers: int,
        *,
        closed: Callable[[], bool],
        heartbeat: Callable[[str], str],
        run_date: Callable[[str, ReportJobRequest, date, str | None], DayResult],
    ) -> None:
        self.store = store
        self.lock = lock
        self.closed = closed
        self.heartbeat = heartbeat
        self.run_date = run_date
        self.executor = ThreadPoolExecutor(
            max_workers=max(1, min(int(max_workers), 4)),
            thread_name_prefix="cognitrade-report-job",
        )
        self.futures: dict[str, Future[None]] = {}
        self.active_jobs: set[str] = set()

    def close(self) -> None:
        self.executor.shutdown(wait=False, cancel_futures=False)

    def submit(self, job_id: str, attempt_id: str) -> None:
        if self.closed():
            return
        with self.lock:
            active = self.futures.get(job_id)
            if active is not None and not active.done():
                active.add_done_callback(lambda _future: self.submit(job_id, attempt_id))
                return
            future = self.executor.submit(self.execute_job, job_id, attempt_id)
            self.futures[job_id] = future
            future.add_done_callback(lambda current: self.forget_job(job_id, current))

    def forget_job(self, job_id: str, future: Future[None]) -> None:
        with self.lock:
            if self.futures.get(job_id) is future:
                del self.futures[job_id]

    def execute_job(self, job_id: str, attempt_id: str) -> None:
        with self.lock:
            self.active_jobs.add(job_id)
        try:
            claimed = self.store.claim_job(job_id, attempt_id)
            if claimed is not None:
                self.run_attempt(job_id, attempt_id, ReportAttempt.start(*claimed))
        except JobControlRequested as control:
            self.store.settle_control_request(job_id, attempt_id, control.status)
        except Exception as exc:  # noqa: BLE001 - The worker must persist the failure and release the job lease.
            record_runtime_failure("reports.job", exc)
            self.fail_attempt(job_id, attempt_id, exc)
        finally:
            with self.lock:
                self.active_jobs.discard(job_id)

    def run_attempt(self, job_id: str, attempt_id: str, state: ReportAttempt) -> None:
        with self.store.database.session() as session:
            job = session.get(OrchestrationJob, job_id)
            if job is None:
                return
            progress = ReportJobProgress.from_db(job.progress_json)
            state.update_counts(progress)
            job.progress_json = progress.to_db()
        for as_of in state.dates:
            day = as_of.isoformat()
            if day in state.settled:
                continue
            control = self.heartbeat(job_id)
            if control != JobStatus.RUNNING.value:
                raise JobControlRequested(control)
            with self.store.database.session() as session:
                job = session.get(OrchestrationJob, job_id)
                if job is None:
                    return
                progress = ReportJobProgress.from_db(job.progress_json)
                progress.current_date = day
                job.progress_json = progress.to_db()
            self.run_trading_day(job_id, state, as_of)
        self.finish_attempt(job_id, attempt_id, state)

    def run_trading_day(self, job_id: str, state: ReportAttempt, as_of: date) -> None:
        day = as_of.isoformat()
        try:
            result = self.run_date(job_id, state.request, as_of, state.batches.get(day))
            state.record_day(day, result)
        except JobControlRequested:
            raise
        except Exception as exc:  # noqa: BLE001 - Each trading date has a separate outcome in a recoverable job.
            record_runtime_failure("reports.daily_task", exc)
            state.failed += 1
            state.errors.append(parse_job_error(exc, day))
        with self.store.database.session() as session:
            job = session.get(OrchestrationJob, job_id)
            if job is not None:
                progress = ReportJobProgress.from_db(job.progress_json)
                state.merge_day(day, progress)
                job.progress_json = progress.to_db()

    def finish_attempt(self, job_id: str, attempt_id: str, state: ReportAttempt) -> None:
        with self.store.database.session() as session:
            job = session.get(OrchestrationJob, job_id)
            attempt = session.get(JobAttempt, attempt_id)
            if job is None or attempt is None:
                return
            job.status = state.final_status()
            job.completed_at = utc_now()
            job.error_summary = state.errors[-1].message if state.errors else None
            attempt.status = job.status
            attempt.error_summary = job.error_summary
            attempt.artifact_refs_json = [
                {"type": "daily_report_set", "id": report_id} for report_id in state.report_ids
            ]
            attempt.completed_at = utc_now()
            job.lease_owner = None
            job.lease_until = None

    def fail_attempt(self, job_id: str, attempt_id: str, exc: Exception) -> None:
        with self.store.database.session() as session:
            job = session.get(OrchestrationJob, job_id)
            attempt = session.get(JobAttempt, attempt_id)
            if job is not None:
                job.status = JobStatus.FAILED.value
                job.error_summary = str(exc)
                try:
                    progress = ReportJobProgress.from_db(job.progress_json)
                except ValidationError as invalid:
                    # A malformed document must survive lease release for diagnosis.
                    record_runtime_failure("reports.invalid_progress", invalid)
                else:
                    progress.errors = [*progress.errors, parse_job_error(exc, progress.current_date)]
                    job.progress_json = progress.to_db()
                job.completed_at = utc_now()
                job.lease_owner = None
                job.lease_until = None
            if attempt is not None:
                attempt.status = JobStatus.FAILED.value
                attempt.error_summary = str(exc)
                attempt.completed_at = utc_now()
