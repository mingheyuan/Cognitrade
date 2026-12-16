"""Daily holding inputs, canonical reservations, child execution and settlement."""
from __future__ import annotations

import ctypes
import gc
import sqlite3
import sys
import time
from collections.abc import Callable, Iterable, Iterator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from typing import Any, ParamSpec, Protocol, TypedDict, TypeVar, Unpack, cast

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError, OperationalError, SQLAlchemyError
from sqlalchemy.orm import Session

from research_system.common.records import iter_records
from research_system.contracts.holding_reports import FundInputResolver, FundInputs
from research_system.contracts.report_jobs import (
    BatchWindow,
    ReportJobProgress,
    ReportJobRequest,
    ReportStageFields,
)
from research_system.runtime.event_store import record_runtime_failure
from research_system.strategies.contracts import (
    BacktestMode,
    JobStatus,
    ReportSetStatus,
    StrategyDocument,
)
from research_system.strategies.errors import StrategyDomainError
from research_system.strategies.factors import point_in_time_available
from research_system.strategies.jobs.recovery import (
    ChildBatch,
    batch_terminal,
    recover_child_batch,
)
from research_system.strategies.jobs.store import ReportJobStore
from research_system.strategies.models import (
    DailyReportSet,
    OrchestrationJob,
    StrategyAssignment,
    StrategyVersion,
)
from research_system.strategies.service import OwnerScope


class RuntimeScope(TypedDict):
    user_id: str | None
    tenant_id: str | None


def runtime_scope(scope: OwnerScope) -> RuntimeScope:
    if scope.tenant_id == "local" and scope.user_id == "local_development":
        return {"user_id": None, "tenant_id": None}
    return {"user_id": scope.user_id, "tenant_id": scope.tenant_id}


class BundleOptions(TypedDict, total=False):
    fund_bundle_id: str
    single_stock: bool
    stock_name: str | None


class BeginReport(Protocol):
    def __call__(
        self, scope: OwnerScope, *, assignment: StrategyAssignment, version: StrategyVersion, as_of: date,
        pin_hash: str, source_run_id: str | None, source_artifact_id: str | None, fund_payload: dict[str, Any],
        top_n: int, initial_gaps: list[str], effective_date_policy: str,
    ) -> str: ...


class BatchGateway(FundInputResolver, Protocol):
    def resolve_single_stock_input(
        self, *, symbol: str, as_of_date: date, stock_name: str | None,
        user_id: str | None, tenant_id: str | None,
    ) -> FundInputs: ...

    def create_batch(
        self, source_run_id: str | None, *, fund_code: str, profile: str, source_artifact_id: str | None,
        confirm_stale: bool, force: bool, top_n: int, as_of_date: date, pin_set_hash: str,
        canonical_reuse: ReusedAnalyses, report_manifest: dict[str, Any] | None, selected_symbols: list[str] | None,
        user_id: str | None, tenant_id: str | None, **options: Unpack[BundleOptions],
    ) -> Mapping[str, Any]: ...

    def detail(self, batch_id: str, *, user_id: str | None, tenant_id: str | None) -> ChildBatch: ...

    def cancel(self, batch_id: str, *, user_id: str | None, tenant_id: str | None) -> object: ...


@dataclass(frozen=True, slots=True)
class ReportDay:
    job_id: str
    request: ReportJobRequest
    as_of: date
    scope: OwnerScope
    assignment: StrategyAssignment
    version: StrategyVersion
    document: StrategyDocument
    pin_hash: str
    uzi_pin_hash: str
    building_id: str | None
    source_run_id: str | None
    previous_batch_id: str | None

    @property
    def single_stock(self) -> bool:
        return self.assignment.mode == BacktestMode.SINGLE_STOCK.value

    @property
    def top_n(self) -> int:
        return 1 if self.single_stock else self.document.report_inputs.top_n


@dataclass(frozen=True, slots=True)
class FundInput:
    frozen: dict[str, Any]
    payload: dict[str, Any]
    source_run_id: str | None
    source_artifact_id: str | None
    bundle_id: str | None
    verified: bool


@dataclass(frozen=True, slots=True)
class PreparedDay:
    day: ReportDay
    fund: FundInput
    report_set_id: str
    manifest: dict[str, Any] | None
    hashes: dict[str, str]


@dataclass(frozen=True, slots=True)
class DayResult:
    report_set_id: str
    batch_id: str | None
    failed_symbols: list[str]
    report_status: str
    report_coverage: float


class WaitForChild(Protocol):
    def __call__(
        self, batch_id: str, scope: OwnerScope, *, job_id: str, canonical_keys: set[str], timeout_seconds: int,
    ) -> ChildBatch: ...


class RecordProgress(Protocol):
    def __call__(
        self, job_id: str, state: Mapping[str, Any], *, stopping: bool, cancel_error: str | None,
        observation_error: str | None,
    ) -> None: ...


ReusedAnalyses = dict[str, dict[str, Any]]
Reservation = tuple[ReusedAnalyses, dict[str, str]]
P = ParamSpec("P")
T = TypeVar("T")


class _BatchObservation:
    """Keep the first storage failure until the owned child has actually exited."""

    def __init__(self) -> None:
        self.error: Exception | None = None
        self.timed_out = False
        self.pending_control: str | None = None
        self.cancel_sent = False
        self.cancel_error: str | None = None

    @property
    def stopping(self) -> bool:
        return bool(self.pending_control or self.timed_out or self.error)

    def request_cancel(
        self, refresh_due: bool, gateway: BatchGateway, batch_id: str, scope: OwnerScope,
    ) -> bool:
        if self.cancel_sent or not self.stopping or (self.cancel_error and not refresh_due):
            return False
        try:
            gateway.cancel(batch_id, **runtime_scope(scope))
        except Exception as exc:  # noqa: BLE001 - A failed cancellation request does not end the child task.
            record_runtime_failure("reports.cancel_child", exc)
            self.cancel_error = f"{exc.__class__.__name__}: {exc}"
            return False
        self.cancel_sent = True
        self.cancel_error = None
        return True

    def raise_after_exit(self, batch_id: str) -> None:
        # Only an observed terminal state permits the parent to release ownership.
        if self.error is not None:
            raise self.error
        if self.pending_control:
            raise JobControlRequested(self.pending_control)
        if self.timed_out:
            raise TimeoutError(
                f"holding report batch timed out; cancellation was requested and workers exited: {batch_id}"
            )

    @contextmanager
    def track(self, operation: str) -> Iterator[None]:
        try:
            yield
        except Exception as exc:  # noqa: BLE001 - A failed batch observation does not release the child lease.
            record_runtime_failure(operation, exc)
            self.error = self.error or exc


class JobControlRequested(RuntimeError):
    def __init__(self, status: str) -> None:
        super().__init__(status)
        self.status = status


def _holding_failures(item: Mapping[str, Any]) -> Iterable[Mapping[str, Any]]:
    yield from item.get("retry_history", ())
    if item["status"] == "failed":
        yield {
            "child_run_id": item.get("child_run_id"),
            "failure_reason_code": item.get("failure_reason_code") or "holding_stock_report_failed",
        }


def find_day_reports(
    session: Session, scope: OwnerScope, fund_code: str, as_of: date, pin_hash: str,
) -> tuple[DailyReportSet | None, DailyReportSet | None]:
    revisions = (
        select(DailyReportSet)
        .where(
            DailyReportSet.tenant_id == scope.tenant_id,
            DailyReportSet.user_id == scope.user_id,
            DailyReportSet.fund_code == fund_code,
            DailyReportSet.as_of_date == as_of,
            DailyReportSet.pin_set_hash == pin_hash,
        )
        .order_by(DailyReportSet.revision.desc())
        .limit(1)
    )
    existing = session.scalar(revisions.where(DailyReportSet.status.in_(["final", "final_partial", "blocked"])))
    building = session.scalar(revisions.where(DailyReportSet.status == ReportSetStatus.BUILDING.value))
    return existing, building


def pinned_fund_bundle(request: ReportJobRequest, as_of: date) -> str | None:
    selected = (request.fund_bundle_id.strip() or None) if request.fund_bundle_id is not None else None
    # Only a full rerun may discard the date-specific binding from the earlier run.
    return selected if request.full_rerun else request.fund_bundle_ids.get(as_of.isoformat()) or selected


_DAILY_TIMEOUT = 30 * 60
_PROFILE_TIMEOUTS = {"lite": 3600, "medium": 7200, "deep": 10800}


@dataclass(frozen=True, slots=True)
class ReportBatchRunner:
    jobs: ReportJobStore
    gateway: BatchGateway
    historical_backfill_batch_timeout_seconds: int

    def open_day(self, day: ReportDay, fund: FundInput, begin: BeginReport) -> str:
        if day.building_id is not None:
            return day.building_id
        try:
            return begin(
                day.scope, assignment=day.assignment, version=day.version, as_of=day.as_of, pin_hash=day.pin_hash,
                source_run_id=fund.source_run_id, source_artifact_id=fund.source_artifact_id,
                fund_payload=fund.payload, top_n=day.top_n,
                initial_gaps=[] if fund.verified else ["point_in_time_unverified"],
                effective_date_policy=day.request.effective_date_policy,
            )
        except IntegrityError:
            return self._latest_report_set_id(
                day.scope, fund_code=day.assignment.fund_code, as_of=day.as_of, pin_hash=day.pin_hash,
            )

    def _latest_report_set_id(
        self,
        scope: OwnerScope,
        *,
        fund_code: str,
        as_of: date,
        pin_hash: str,
    ) -> str:
        with self.jobs.database.session() as session:
            report_set = session.scalar(
                select(DailyReportSet)
                .where(
                    DailyReportSet.tenant_id == scope.tenant_id,
                    DailyReportSet.user_id == scope.user_id,
                    DailyReportSet.fund_code == fund_code,
                    DailyReportSet.as_of_date == as_of,
                    DailyReportSet.pin_set_hash == pin_hash,
                )
                .order_by(DailyReportSet.revision.desc())
                .limit(1)
            )
            if report_set is None:
                raise StrategyDomainError(
                    "daily_report_set_not_found",
                    "并发日报创建后未找到可复用版本",
                    status_code=500,
                )
            return report_set.id

    def resolve_bundle(self, day: ReportDay, bundle_id: str | None) -> FundInput:
        if day.single_stock:
            equity = self.gateway.resolve_single_stock_input(
                symbol=day.assignment.fund_code, as_of_date=day.as_of,
                stock_name=day.assignment.fund_name, **runtime_scope(day.scope),
            )
            return FundInput(equity["frozen"], equity["fund_payload"], None, None, None, True)

        # Only the database-backed lineage path enters this method. Run-only
        # providers can return None during estimation and use fund_from_run.
        inputs = self.gateway.resolve_fund_input(
            fund_code=day.assignment.fund_code,
            as_of_date=day.as_of,
            fund_bundle_id=bundle_id,
            **runtime_scope(day.scope),
        )
        resolved = cast(FundInputs, inputs)
        frozen = resolved["frozen"]
        pinned_id = frozen["fund_bundle_id"]
        with self.jobs.database.session() as session:
            job = session.scalars(select(OrchestrationJob).where(OrchestrationJob.id == day.job_id)).one()
            stored = ReportJobRequest.from_db(job.request_json)
            stored.fund_bundle_ids = {**stored.fund_bundle_ids, day.as_of.isoformat(): pinned_id}
            job.request_json = stored.to_db()
            day.request.fund_bundle_ids = stored.fund_bundle_ids
        artifact_id = frozen.get("source_artifact_id")
        return FundInput(
            frozen, resolved["fund_payload"], day.source_run_id, str(artifact_id) if artifact_id else None,
            pinned_id, True,
        )

    def run_day(
        self,
        *,
        job_id: str,
        request: ReportJobRequest,
        as_of: date,
        previous_batch_id: str | None,
        prepare: Callable[[str, ReportJobRequest, date, str | None], PreparedDay | DayResult],
        reserve: Callable[[PreparedDay, list[str] | None], Reservation],
        publish: Callable[[PreparedDay, ChildBatch, dict[str, str]], None],
        wait: WaitForChild,
        record: RecordProgress,
        finalize: Callable[[PreparedDay, ChildBatch], list[str]],
    ) -> DayResult:
        match prepare(job_id, request, as_of, previous_batch_id):
            case DayResult() as settled:
                return settled
            case PreparedDay() as prepared:
                day = prepared.day
        timeout = self.batch_timeout_seconds(
            {"dates": request.dates, "research_profile": request.research_profile},
            profile=day.document.report_inputs.research_profile,
        )
        selected = None if request.full_rerun else request.retry_symbols
        batch = None
        prior = day.previous_batch_id
        if prior:
            batch, selected = recover_child_batch(
                self.gateway.detail(prior, **runtime_scope(day.scope)), selected,
                record=lambda current: record(
                    job_id, current, stopping=False, cancel_error=None, observation_error=None,
                ),
                wait=lambda: wait(prior, day.scope, job_id=job_id, canonical_keys=set(), timeout_seconds=timeout),
                reserve=lambda symbols: reserve(prepared, symbols),
                publish=lambda current, owned: publish(prepared, current, owned),
            )
        if batch is None:
            reuse, owned = reserve(prepared, selected)
            batch = self.submit_and_wait(prepared, selected, reuse, owned, timeout, wait)
            publish(prepared, batch, owned)
        failures = finalize(prepared, batch)
        gc.collect()
        if sys.platform.startswith("linux"):
            ctypes.CDLL("libc.so.6").malloc_trim(0)
        return self.day_result(prepared.report_set_id, batch, failures)

    def submit_and_wait(
        self, prepared: PreparedDay, selected: list[str] | None, reuse: ReusedAnalyses, owned: dict[str, str],
        timeout: int, wait: WaitForChild,
    ) -> ChildBatch:
        day, fund = prepared.day, prepared.fund
        options: BundleOptions = {"fund_bundle_id": fund.bundle_id} if fund.bundle_id else {}
        if day.single_stock:
            options["single_stock"] = True
            options["stock_name"] = day.assignment.fund_name
        submitted = self.gateway.create_batch(
            fund.source_run_id,
            fund_code=day.assignment.fund_code,
            profile=day.document.report_inputs.research_profile,
            source_artifact_id=fund.source_artifact_id,
            confirm_stale=True,
            force=bool(day.request.retry or selected),
            top_n=day.top_n,
            as_of_date=day.as_of,
            pin_set_hash=day.uzi_pin_hash,
            canonical_reuse=reuse,
            report_manifest=prepared.manifest,
            selected_symbols=selected,
            **runtime_scope(day.scope),
            **options,
        )
        batch_id = submitted["batch_id"]
        self.record_inflight_batch(day.job_id, day.as_of, prepared.report_set_id, batch_id)
        return wait(batch_id, day.scope, job_id=day.job_id, canonical_keys=set(owned.values()), timeout_seconds=timeout)

    def day_result(self, report_set_id: str, batch: Mapping[str, Any] | None, failures: list[str]) -> DayResult:
        batch_id = batch["batch_id"] if batch is not None else None
        with self.jobs.database.session() as session:
            row = session.get(DailyReportSet, report_set_id)
            if row is None:
                return DayResult(report_set_id, batch_id, failures, "unknown", 0.0)
            return DayResult(report_set_id, batch_id, failures, row.status, float(row.coverage or 0.0))

    def record_inflight_batch(
        self, job_id: str, as_of: date, report_set_id: str, batch_id: str | None,
    ) -> None:
        """Expose persisted work before waiting; never replace sibling progress."""

        with self.jobs.database.session() as session:
            job = session.get(OrchestrationJob, job_id)
            if job is None:
                return
            progress = ReportJobProgress.from_db(job.progress_json)
            progress.report_set_ids = list(dict.fromkeys([*progress.report_set_ids, report_set_id]))
            if batch_id:
                progress.batches = {**progress.batches, as_of.isoformat(): batch_id}
            job.progress_json = progress.to_db()


    def poll(self, operation: Callable[P, T], *args: P.args, **kwargs: P.kwargs) -> T:
        for attempt in range(4):
            try:
                return operation(*args, **kwargs)
            except (OperationalError, sqlite3.OperationalError) as exc:
                message = str(exc.orig if isinstance(exc, OperationalError) else exc).lower()
                if not self.jobs.database.is_sqlite or not (
                    "database is locked" in message or "database table is locked" in message
                ):
                    raise
                time.sleep(0.05 * 2**attempt)
        return operation(*args, **kwargs)

    def wait_batch(
        self, batch_id: str, scope: OwnerScope, *, job_id: str,
        canonical_keys: set[str] | None, timeout_seconds: int | None,
        heartbeat: Callable[[str], str], refresh_keys: Callable[[str, set[str]], None],
        record: RecordProgress,
    ) -> ChildBatch:
        timeout = _DAILY_TIMEOUT if timeout_seconds is None else int(timeout_seconds)
        deadline = time.monotonic() + timeout
        next_heartbeat = time.monotonic()
        observation = _BatchObservation()
        state: Mapping[str, Any] = {}
        while True:
            observation.timed_out = observation.timed_out or time.monotonic() >= deadline
            refresh_due = time.monotonic() >= next_heartbeat
            if refresh_due:
                if not observation.timed_out:
                    with observation.track("reports.heartbeat"):
                        control = self.poll(heartbeat, job_id)
                        if control != JobStatus.RUNNING.value:
                            observation.pending_control = control
                with observation.track("reports.canonical_heartbeat"):
                    self.poll(refresh_keys, job_id, canonical_keys or set())
                next_heartbeat = time.monotonic() + 3.0
            if observation.request_cancel(refresh_due, self.gateway, batch_id, scope):
                refresh_due = True
            if not refresh_due:
                time.sleep(0.25)
                continue
            with observation.track("reports.read_child"):
                state = self.poll(self.gateway.detail, batch_id, **runtime_scope(scope))
            terminal = batch_terminal(cast(ChildBatch, state))
            with observation.track("reports.write_progress"):
                self.poll(
                    record, job_id, state, stopping=not terminal and observation.stopping,
                    cancel_error=None if terminal else observation.cancel_error,
                    observation_error=str(observation.error) if observation.error else None,
                )
            if terminal:
                observation.raise_after_exit(batch_id)
                return cast(ChildBatch, state)
            time.sleep(0.25)

    def record_batch_execution_progress(
        self, job_id: str, state: Mapping[str, Any], *, stopping: bool,
        cancel_error: str | None = None,
        observation_error: str | None = None,
    ) -> None:
        """Persist a bounded summary, never raw Bundles or graph artifacts."""
        holdings, running, stage_progress, measured = parse_batch_progress(state)
        completed = sum(row.get("status") in {"completed", "completed_partial", "failed", "cancelled", "unsupported"}
                        for row in holdings)
        stage = "cancelling" if stopping else "holding_analysis" if state.get("status") == "running" else "batch_terminal"
        action = "正在取消并等待持仓请求退出" if stopping else str(stage_progress.get("current_action") or (
            f"正在执行持仓 {running.get('symbol')}" if running else f"持仓批次 {state.get('status')}"
        ))
        with self.jobs.database.write_session() as session:
            job = session.get(OrchestrationJob, job_id)
            if job is None:
                return
            progress = ReportJobProgress.from_db(job.progress_json)
            progress.current_stage = stage
            progress.current_action = action
            progress.holding_completed = completed
            progress.holding_total = len(holdings)
            persistence_seconds = round(sum(
                float(metrics.get("persistence_seconds") or 0) for metrics in measured
            ), 6) if measured else None
            progress.render_status = "not_executed_in_job"
            reused = sum(bool(row.get("canonical_reused")) for row in holdings)
            progress.cache_hit_count = reused
            if reused:
                progress.cache_reason = next((str(row["cache_reason"]) for row in holdings
                                              if row.get("canonical_reused") and row.get("cache_reason")),
                                             "canonical_key_match")
            if observation_error:
                progress.observation_error = observation_error
            if batch_terminal(cast(ChildBatch, state)):
                record_retry_history(progress, state, holdings)
            job.progress_json = progress.store_batch_observation(
                ReportStageFields.model_validate(stage_progress),
                persistence_seconds=persistence_seconds,
                cancellation_error=cancel_error,
            )
            if job.lease_owner == self.jobs.worker_id:
                job.lease_until = datetime.now(UTC) + timedelta(seconds=60)

    def batch_timeout_seconds(
        self,
        request: BatchWindow,
        *,
        profile: str | None = None,
    ) -> int:
        selected_profile = profile or request.get("research_profile")
        profile_timeout = (
            _PROFILE_TIMEOUTS.get(
                selected_profile.strip().lower(), _DAILY_TIMEOUT
            )
            if selected_profile else _DAILY_TIMEOUT
        )
        if len(request["dates"]) > 1:
            return max(
                self.historical_backfill_batch_timeout_seconds,
                profile_timeout,
            )
        return profile_timeout

def parse_batch_progress(
    state: Mapping[str, Any],
) -> tuple[list[Mapping[str, Any]], Mapping[str, Any], Mapping[str, Any], list[Mapping[str, Any]]]:
    # A child observed during cancellation may not yet have emitted holdings or timing data.
    holdings: list[Mapping[str, Any]] = [row for row in state.get("holdings") or [] if isinstance(row, dict)]
    running = next((row for row in holdings if row.get("status") == "running"), {})
    stage_progress = dict(running.get("progress") or state.get("progress") or {})
    measured = [
        row["execution_metrics"] for row in holdings
        if isinstance(row.get("execution_metrics"), dict) and not row.get("canonical_reused")
    ]
    return holdings, running, stage_progress, measured


def record_retry_history(
    progress: ReportJobProgress, state: Mapping[str, Any], holdings: list[Mapping[str, Any]],
) -> None:
    # Recovery can observe the same terminal batch again before
    # submitting a replacement. Keep each failed attempt once.
    history = progress.retry_history
    for item in holdings:
        for failure in _holding_failures(item):
            entry = {
                "as_of_date": progress.current_date, "batch_id": state["batch_id"],
                "symbol": item["symbol"], **failure,
            }
            if entry not in history:
                history.append(entry)
    progress.retry_history = history


class RunHistory(Protocol):
    def history(self, *, user_id: str | None, tenant_id: str | None) -> Iterable[Mapping[str, Any]]: ...


class RunArtifacts(Protocol):
    def __call__(
        self, run_id: str, scope: OwnerScope, *, artifact_type: str | None,
    ) -> list[dict[str, Any]]: ...


class FreezeHoldings(Protocol):
    def __call__(
        self, artifacts: list[dict[str, Any]], *, fund_code: str, top_n: int, now: date,
    ) -> dict[str, Any]: ...


def fund_from_run(
    day: ReportDay, bundle_id: str | None, history: RunHistory, read_artifacts: RunArtifacts,
    freeze: FreezeHoldings,
) -> FundInput | None:
    assignment, document, as_of = day.assignment, day.document, day.as_of
    source_run_id = day.source_run_id
    if source_run_id is None:
        source_run_id = find_latest_fund_run(history, read_artifacts, day.scope, assignment.fund_code, as_of)
    if source_run_id is None:
        return None
    artifacts = read_artifacts(source_run_id, day.scope, artifact_type=None)
    snapshot = next(
        (row for row in reversed(artifacts) if row.get("artifact_type") == "fund_snapshot"),
        None,
    )
    if snapshot is None:
        raise StrategyDomainError("fund_snapshot_unavailable", "来源运行没有 fund_snapshot", status_code=409)
    frozen = freeze(
        [snapshot], fund_code=assignment.fund_code,
        top_n=document.report_inputs.top_n, now=as_of,
    )
    pit_verified, availability = parse_availability(snapshot, as_of)
    fund_payload = {
        **parse_fund_candidate(snapshot, assignment.fund_code),
        **parse_fund_analysis(artifacts, assignment.fund_code),
        "holding_source": frozen.get("holding_source"),
        "is_fund_of_funds": frozen.get("is_fund_of_funds"),
        "disclosure_date": frozen.get("disclosure_date"),
        "disclosure_age_days": frozen.get("disclosure_age_days"),
        "stale_level": frozen.get("stale_level"),
        "report_allowed": pit_verified,
        "critical_count": 0 if pit_verified else 1,
        "point_in_time_verified": pit_verified,
        "availability": availability,
    }
    artifact_id = snapshot.get("artifact_id")
    return FundInput(
        frozen, fund_payload, source_run_id, str(artifact_id) if artifact_id else None, bundle_id, pit_verified,
    )


def find_latest_fund_run(
    history: RunHistory,
    read_artifacts: RunArtifacts,
    scope: OwnerScope,
    fund_code: str,
    as_of: date,
) -> str | None:
    rows = history.history(**runtime_scope(scope))
    for row in rows:
        if row.get("intent") != "fund_research":
            continue
        run_id = row.get("run_id")
        if not run_id:
            continue
        run_id = str(run_id)
        try:
            artifacts = read_artifacts(run_id, scope, artifact_type="fund_snapshot")
        except (OSError, ValueError, SQLAlchemyError) as exc:
            # Older runs remain candidates if this stored run cannot be read.
            record_runtime_failure("reports.read_fund_run", exc)
            continue
        snapshot = artifacts[-1] if artifacts else None
        if snapshot and parse_fund_candidate(snapshot, fund_code):
            available, _ = parse_availability(snapshot, as_of)
            if available:
                return run_id
    return None


def parse_fund_candidate(snapshot: Mapping[str, Any], fund_code: str) -> dict[str, object]:
    content = dict(snapshot.get("content") or {})
    for row in iter_records(content.get("funds") or []):
        if str(row.get("fund_code") or "") == str(fund_code):
            return dict(row)
    return {}


def parse_fund_analysis(artifacts: Sequence[Mapping[str, Any]], fund_code: str) -> dict[str, object]:
    artifact = next(
        (row for row in reversed(artifacts) if row.get("artifact_type") == "fund_analysis"),
        None,
    )
    content = dict((artifact or {}).get("content") or {})
    for key in ("funds", "results", "analyses"):
        for row in iter_records(content.get(key) or []):
            if str(row.get("fund_code") or "") == str(fund_code):
                return dict(row)
    return content if str(content.get("fund_code") or "") == str(fund_code) else {}


def parse_availability(snapshot: Mapping[str, Any], as_of: date) -> tuple[bool, dict[str, object]]:
    created_at = str(snapshot.get("created_at") or "") or None
    source_refs = list(iter_records(snapshot.get("source_refs") or []))
    published_at = next((str(row.get("published_at")) for row in source_refs if row.get("published_at")), None)
    first_seen_at = next(
        (
            str(row.get("first_seen_at") or row.get("retrieved_at"))
            for row in source_refs
            if row.get("first_seen_at") or row.get("retrieved_at")
        ),
        created_at,
    )
    available = point_in_time_available(
        as_of_date=as_of,
        published_at=published_at,
        first_seen_at=first_seen_at,
    )
    return available, {
        "published_at": published_at,
        "first_seen_at": first_seen_at,
        "retrieved_at": created_at or first_seen_at,
    }
