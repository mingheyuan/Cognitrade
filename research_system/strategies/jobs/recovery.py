"""Requeue interrupted jobs and settle a prior child before its replacement."""
from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from threading import RLock
from typing import NotRequired, TypedDict

from sqlalchemy import select

from research_system.contracts.report_jobs import ReportJobProgress
from research_system.strategies.contracts import JobStatus
from research_system.strategies.jobs.store import ReportJobStore
from research_system.strategies.models import OrchestrationJob


class BatchHolding(TypedDict):
    symbol: str
    status: str
    supported: bool
    report_available: bool


class ChildBatch(TypedDict):
    status: str
    holdings: list[BatchHolding]
    cancel_requested: NotRequired[bool]


def batch_terminal(batch: ChildBatch) -> bool:
    terminal = {"completed", "completed_partial", "failed", "cancelled", "unsupported"}
    return batch.get("status") in terminal and all(
        item.get("status") in terminal for item in batch.get("holdings", [])
    )


def recover_child_batch(
    batch: ChildBatch,
    selected: list[str] | None,
    *,
    record: Callable[[ChildBatch], None],
    wait: Callable[[], ChildBatch],
    reserve: Callable[[list[str] | None], tuple[object, dict[str, str]]],
    publish: Callable[[ChildBatch, dict[str, str]], None],
) -> tuple[ChildBatch | None, list[str] | None]:
    terminal_on_arrival = batch_terminal(batch)
    if terminal_on_arrival:
        record(batch)
    else:
        batch = wait()
    # Publish the original reservations once, including when a failed subset will rerun.
    _, owned = reserve(selected)
    publish(batch, owned)
    if not terminal_on_arrival or batch.get("cancel_requested") or batch["status"] == "cancelled":
        return batch, selected
    failed = [
        item["symbol"] for item in batch["holdings"]
        if item["supported"] and item["status"] != "completed" and not item["report_available"]
        and (selected is None or item["symbol"] in selected)
    ]
    return (None, failed) if failed else (batch, selected)


@dataclass(frozen=True, slots=True)
class ReportJobRecovery:
    store: ReportJobStore
    lock: RLock
    active_jobs: set[str]

    def requeue_interrupted_jobs(self, *, startup: bool) -> list[tuple[str, str]]:
        now = datetime.now(UTC)
        running = OrchestrationJob.status == JobStatus.RUNNING.value
        recoverable = running & (OrchestrationJob.lease_until <= now)
        if startup:
            recoverable |= (OrchestrationJob.status == JobStatus.QUEUED.value) | (
                running & OrchestrationJob.lease_until.is_(None)
            )
        recover: list[tuple[str, str]] = []
        with self.lock, self.store.database.session() as session:
            query = select(OrchestrationJob).where(recoverable).with_for_update(skip_locked=True)
            for job in session.scalars(query):
                if job.id in self.active_jobs:
                    continue
                attempts = self.store.repository.list_attempts(session, job.id)
                if job.status == JobStatus.RUNNING.value and attempts:
                    attempts[-1].status = JobStatus.FAILED.value
                    attempts[-1].error_summary = "worker_lease_expired"
                    attempts[-1].completed_at = now
                attempt = (
                    attempts[-1]
                    if attempts and attempts[-1].status == JobStatus.QUEUED.value
                    else self.store.new_attempt(
                        session, job, ReportJobProgress.from_db(job.progress_json), selected_nodes=[]
                    )
                )
                job.status = JobStatus.QUEUED.value
                job.lease_owner = None
                job.lease_until = None
                recover.append((job.id, attempt.id))
        return recover
