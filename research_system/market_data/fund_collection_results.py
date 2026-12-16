"""Persist one fund holdings result per task, business date and attempt."""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from threading import RLock
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from research_system.common.records import parse_values
from research_system.contracts.collection_jobs import CollectionJobProgress
from research_system.market_data.contracts import CollectionStatus
from research_system.market_data.fund_collection_jobs import (
    FundChildRun,
    FundClaim,
    FundExpansionFailure,
    lock_fund_job,
    parent_task,
    parse_fund_checkpoint,
)
from research_system.market_data.fund_collection_leases import owns_active_parent_lease
from research_system.market_data.fund_collection_publication import (
    FundCollectionPublication,
    parse_task_checkpoint,
)
from research_system.market_data.models import (
    MarketDataBundle,
    MarketDataCollectionJob,
    MarketDataCollectionTask,
    MarketDataCollectionTaskResult,
    MarketDataSnapshot,
)
from research_system.persistence.database import StrategyDatabase


def upsert_fund_result(
    session: Session,
    *,
    task: MarketDataCollectionTask,
    as_of_date: date,
    attempt: int,
    status: str,
    provider_status: str,
    snapshot_id: str | None,
    metrics: dict[str, object],
    error_code: str | None,
    error_message: str | None,
    retryable: bool,
    started_at: datetime | None,
    completed_at: datetime,
) -> None:
    result = session.scalar(
        select(MarketDataCollectionTaskResult).where(
            MarketDataCollectionTaskResult.task_id == task.id,
            MarketDataCollectionTaskResult.as_of_date == as_of_date,
            MarketDataCollectionTaskResult.attempt == attempt,
        )
    )
    if result is None:
        result = MarketDataCollectionTaskResult(
            task_id=task.id,
            as_of_date=as_of_date,
            attempt=attempt,
            status=status,
        )
        session.add(result)
    result.status = status
    result.provider_status = provider_status
    result.snapshot_id = snapshot_id
    result.metrics_json = metrics
    result.error_code = error_code
    result.error_message = error_message
    result.retryable = retryable
    result.started_at = started_at
    result.completed_at = completed_at


def locked_running_pair(
    session: Session,
    job_id: str,
    task_id: str,
    lease_owner: str,
    now: datetime,
) -> tuple[MarketDataCollectionJob, MarketDataCollectionTask] | None:
    job = lock_fund_job(session, job_id)
    task = session.get(MarketDataCollectionTask, task_id)
    if job is None or task is None:
        return None
    if not owns_active_parent_lease(job, task, lease_owner=lease_owner, now=now):
        return None
    return job, task


def locked_terminal_pair(
    session: Session,
    job_id: str,
    lease_owner: str | None,
    now: datetime,
) -> tuple[MarketDataCollectionJob, MarketDataCollectionTask] | None:
    job = lock_fund_job(session, job_id)
    if job is None:
        return None
    task = parent_task(session, job.id)
    # A failed claim may have no token. Preserve that error path separately from claimed work.
    if lease_owner is not None and not owns_active_parent_lease(
        job,
        task,
        lease_owner=lease_owner,
        now=now,
        allow_cancel_requested=True,
    ):
        return None
    return job, task


def release_pair(job: MarketDataCollectionJob, task: MarketDataCollectionTask, now: datetime) -> None:
    for row in (task, job):
        row.lease_owner = None
        row.lease_until = None
        row.updated_at = now
        row.completed_at = now


def parse_child_ids(checkpoint: Mapping[str, Any]) -> list[str]:
    return parse_values(checkpoint.get("child_job_ids"))


def parse_child_runs(checkpoint: Mapping[str, Any]) -> list[Mapping[str, Any]]:
    return parse_values(checkpoint.get("child_runs"))


def replace_latest_run(runs: list[Mapping[str, Any]], run: FundChildRun) -> bool:
    for index in range(len(runs) - 1, -1, -1):
        if str(runs[index].get("job_id") or "") == run["job_id"]:
            runs[index] = dict(run)
            return True
    return False


def mark_parent_cancelled(
    job: MarketDataCollectionJob,
    task: MarketDataCollectionTask,
    now: datetime,
) -> None:
    task.status = CollectionStatus.CANCELLED.value
    task.retryable = False
    job.status = CollectionStatus.CANCELLED.value
    job.cancel_requested = True
    job.progress_json = CollectionJobProgress(
        completed=1,
        total=1,
        by_status={CollectionStatus.CANCELLED.value: 1},
    ).to_db()
    release_pair(job, task, now)


def record_completed_holdings(
    job: MarketDataCollectionJob,
    task: MarketDataCollectionTask,
    now: datetime,
    snapshot: MarketDataSnapshot,
    bundle: MarketDataBundle | None,
    holdings: Sequence[Mapping[str, Any]],
    child_runs: list[FundChildRun],
    remaining: dict[str, list[str]],
    completed_count: int,
    stock_bundles: dict[str, dict[str, str]],
) -> None:
    checkpoint = parse_fund_checkpoint(job)
    checkpoint.pop("retry_scope_by_symbol", None)
    checkpoint.update(
        {
            "holdings": [
                {**holding, "missing_dimensions": remaining[holding["symbol"]]} for holding in holdings
            ],
            "child_total_count": len(holdings),
            "child_complete_count": completed_count,
            "child_missing_by_symbol": {
                symbol: dimensions for symbol, dimensions in remaining.items() if dimensions
            },
            "stock_bundles_by_symbol": stock_bundles,
            "last_child_runs": child_runs,
            "completed_at": now.isoformat(),
        }
    )
    job.checkpoint_json = checkpoint
    task_checkpoint = {
        **parse_task_checkpoint(task),
        "parent_snapshot_id": snapshot.id,
        "child_complete_count": completed_count,
        "child_total_count": len(holdings),
    }
    if bundle is not None:
        task_checkpoint["parent_bundle_id"] = bundle.id
    task.checkpoint_json = task_checkpoint


def settle_holdings(
    job: MarketDataCollectionJob,
    task: MarketDataCollectionTask,
    claimed: FundClaim,
    complete: bool,
    completed_count: int,
    total: int,
    now: datetime,
    local_today: Callable[[], date],
) -> None:
    final_status = CollectionStatus.SUCCEEDED.value if complete else CollectionStatus.PARTIAL.value
    task.status = final_status
    task.retryable = (
        not complete
        and claimed["as_of_date"] == local_today()
        and claimed["attempt"] < task.max_attempts
    )
    task.last_error_code = None if complete else "fund_child_collection_incomplete"
    task.last_error_message = None if complete else "一个或多个持仓股票仍缺少报告所需行情维度"
    task.next_retry_at = (
        now + timedelta(seconds=min(60, 2 ** claimed["attempt"])) if task.retryable else None
    )
    job.status = final_status
    job.progress_json = CollectionJobProgress(
        completed=1,
        total=1,
        by_status={final_status: 1},
        child_complete=completed_count,
        child_total=total,
    ).to_db()
    job.error_summary = task.last_error_code
    release_pair(job, task, now)


@dataclass
class FundCollectionResults:
    database: StrategyDatabase
    lock: RLock
    collection_time: Callable[[], datetime]
    local_today: Callable[[], date]
    publication: FundCollectionPublication

    def complete_parent(
        self,
        claimed: FundClaim,
        *,
        snapshot: MarketDataSnapshot,
        bundle: MarketDataBundle | None,
        holdings: Sequence[Mapping[str, Any]],
        child_runs: list[FundChildRun],
        remaining: dict[str, list[str]],
        completed_count: int,
        stock_bundles: dict[str, dict[str, str]],
    ) -> bool:
        complete = completed_count == len(holdings) == 10
        now = self.collection_time()
        with self.database.session() as session:
            pair = locked_running_pair(
                session, claimed["job_id"], claimed["task_id"], claimed["lease_owner"], now
            )
            if pair is None:
                return False
            job, task = pair
            record_completed_holdings(
                job,
                task,
                now,
                snapshot,
                bundle,
                holdings,
                child_runs,
                remaining,
                completed_count,
                stock_bundles,
            )
            settle_holdings(
                job, task, claimed, complete, completed_count, len(holdings), now, self.local_today
            )
            upsert_fund_result(
                session,
                task=task,
                as_of_date=claimed["as_of_date"],
                attempt=claimed["attempt"],
                status="succeeded" if complete else "partial",
                provider_status=("fund_and_children_ready" if complete else "fund_ready_child_gaps"),
                snapshot_id=snapshot.id,
                metrics={
                    "bundle_id": bundle.id if bundle is not None else None,
                    "manifest_hash": bundle.manifest_hash if bundle is not None else None,
                    "holdings_count": len(holdings),
                    "child_complete_count": completed_count,
                    "child_job_ids": parse_child_ids(job.checkpoint_json),
                },
                error_code=task.last_error_code,
                error_message=None if complete else "持仓股票行情维度尚未完整",
                retryable=task.retryable,
                started_at=job.started_at,
                completed_at=now,
            )
            self.publication.recompute_candidate(session, job)
            return True

    def fail_parent(
        self,
        job_id: str,
        error: FundExpansionFailure,
        *,
        lease_owner: str | None,
    ) -> bool:
        now = self.collection_time()
        with self.database.session() as session:
            pair = locked_terminal_pair(session, job_id, lease_owner, now)
            if pair is None:
                return False
            job, task = pair
            if lease_owner is not None and job.cancel_requested:
                mark_parent_cancelled(job, task, now)
                return True
            retryable = bool(error.retryable and task.attempt_count < task.max_attempts)
            task.status = CollectionStatus.FAILED.value
            task.retryable = retryable
            task.last_error_code = error.code
            task.last_error_message = error.message
            task.next_retry_at = (
                now + timedelta(seconds=min(60, 2**task.attempt_count)) if retryable else None
            )
            checkpoint = parse_fund_checkpoint(job)
            checkpoint["last_error"] = {
                "code": error.code,
                "message": error.message,
                "retryable": retryable,
                "at": now.isoformat(),
            }
            job.checkpoint_json = checkpoint
            job.status = CollectionStatus.FAILED.value
            job.progress_json = CollectionJobProgress(
                completed=1,
                total=1,
                by_status={CollectionStatus.FAILED.value: 1},
            ).to_db()
            job.error_summary = f"{error.code}: {error.message}"
            release_pair(job, task, now)
            upsert_fund_result(
                session,
                task=task,
                as_of_date=task.start_date,
                attempt=task.attempt_count,
                status="data_gap" if error.provider_status == "pit_not_supported" else "failed",
                provider_status=error.provider_status,
                snapshot_id=error.snapshot_id,
                metrics={},
                error_code=error.code,
                error_message=error.message,
                retryable=retryable,
                started_at=job.started_at,
                completed_at=now,
            )
            return True

    def cancel_parent(self, job_id: str, *, lease_owner: str | None) -> bool:
        now = self.collection_time()
        with self.lock, self.database.session() as session:
            pair = locked_terminal_pair(session, job_id, lease_owner, now)
            if pair is None:
                return False
            mark_parent_cancelled(*pair, now)
            return True

    def checkpoint_parent_snapshot(
        self,
        job_id: str,
        task_id: str,
        snapshot: MarketDataSnapshot,
        *,
        lease_owner: str,
    ) -> bool:
        return self._update_checkpoint(
            job_id,
            task_id,
            {
                "parent_snapshot_id": snapshot.id,
                "parent_snapshot_hash": snapshot.content_hash,
                "parent_snapshot_status": snapshot.status,
            },
            lease_owner=lease_owner,
        )

    def checkpoint_parent_bundle_and_holdings(
        self,
        job_id: str,
        task_id: str,
        *,
        bundle: MarketDataBundle | None,
        holdings: Sequence[Mapping[str, Any]],
        lease_owner: str,
    ) -> bool:
        values: dict[str, object] = {
            "holdings": holdings,
            "child_total_count": len(holdings),
            "child_complete_count": 0,
        }
        if bundle is not None:
            values.update(
                {
                    "parent_bundle_id": bundle.id,
                    "parent_bundle_hash": bundle.manifest_hash,
                }
            )
        return self._update_checkpoint(
            job_id,
            task_id,
            values,
            lease_owner=lease_owner,
        )

    def append_child_checkpoint(
        self,
        job_id: str,
        task_id: str,
        run: FundChildRun,
        *,
        lease_owner: str,
    ) -> bool:
        now = self.collection_time()
        with self.database.session() as session:
            pair = locked_running_pair(session, job_id, task_id, lease_owner, now)
            if pair is None:
                return False
            job, task = pair
            checkpoint = parse_fund_checkpoint(job)
            ids = parse_child_ids(checkpoint)
            if run["job_id"] not in ids:
                ids.append(run["job_id"])
            runs = parse_child_runs(checkpoint)
            if not replace_latest_run(runs, run):
                runs.append(dict(run))
            checkpoint.update({"child_job_ids": ids, "child_runs": runs})
            job.checkpoint_json = checkpoint
            task.checkpoint_json = {**parse_task_checkpoint(task), "child_job_ids": ids}
            job.updated_at = now
            return True

    def replace_child_checkpoint(
        self,
        job_id: str,
        task_id: str,
        run: FundChildRun,
        *,
        lease_owner: str,
    ) -> bool:
        now = self.collection_time()
        with self.database.session() as session:
            pair = locked_running_pair(session, job_id, task_id, lease_owner, now)
            if pair is None:
                return False
            job, _ = pair
            checkpoint = parse_fund_checkpoint(job)
            runs = parse_child_runs(checkpoint)
            replace_latest_run(runs, run)
            checkpoint["child_runs"] = runs
            job.checkpoint_json = checkpoint
            job.updated_at = now
            return True

    def _update_checkpoint(
        self,
        job_id: str,
        task_id: str,
        values: dict[str, object],
        *,
        lease_owner: str,
    ) -> bool:
        now = self.collection_time()
        with self.database.session() as session:
            pair = locked_running_pair(session, job_id, task_id, lease_owner, now)
            if pair is None:
                return False
            job, task = pair
            checkpoint = parse_fund_checkpoint(job)
            checkpoint.update(values)
            job.checkpoint_json = checkpoint
            task.checkpoint_json = {
                **parse_task_checkpoint(task),
                **{key: value for key, value in values.items() if key.startswith("parent_")},
            }
            job.updated_at = now
            task.updated_at = now
            return True
