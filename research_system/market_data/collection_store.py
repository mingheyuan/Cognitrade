"""Transaction boundaries for equity job identity, ownership, locking and progress."""

from __future__ import annotations

from collections import defaultdict
from typing import cast

from sqlalchemy import CursorResult, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from research_system.common.records import parse_record
from research_system.contracts.collection_jobs import (
    ArchiveProgress,
    CollectionJobProgress,
)
from research_system.market_data.collection_jobs import (
    EQUITY_COLLECTION_JOB_TYPES,
    CollectionJobError,
    CollectionLaunch,
    claim_subscription,
    insert_collection_job,
    validate_collection_parent,
    validate_idempotent_job,
)
from research_system.market_data.collection_queries import (
    MAX_COLLECTION_CONCURRENCY,
    MIN_COLLECTION_CONCURRENCY,
    TERMINAL_COLLECTION_STATUSES,
)
from research_system.market_data.models import (
    MarketDataCollectionJob,
    MarketDataCollectionTask,
)
from research_system.persistence.database import StrategyDatabase

DEFAULT_COLLECTION_CONCURRENCY = 5


class CollectionStore:
    def __init__(self, database: StrategyDatabase) -> None:
        self.database = database

    @staticmethod
    def find_idempotent_job(
        session: Session,
        *,
        tenant_id: str,
        user_id: str,
        idempotency_key: str,
    ) -> MarketDataCollectionJob | None:
        return session.scalar(
            select(MarketDataCollectionJob).where(
                MarketDataCollectionJob.tenant_id == tenant_id,
                MarketDataCollectionJob.user_id == user_id,
                MarketDataCollectionJob.idempotency_key == idempotency_key,
            )
        )

    def _existing_job_id(self, session: Session, launch: CollectionLaunch) -> str | None:
        job = self.find_idempotent_job(
            session,
            tenant_id=launch.tenant_id,
            user_id=launch.user_id,
            idempotency_key=launch.idempotency_key,
        )
        if job is None:
            return None
        validate_idempotent_job(job, request=launch.request)
        return job.id

    def _idempotent_replay_job_id(self, launch: CollectionLaunch) -> str | None:
        with self.database.session() as session:
            return self._existing_job_id(session, launch)

    def create_or_replay(self, launch: CollectionLaunch) -> tuple[str, bool]:
        with self.database.session() as session:
            existing = self._existing_job_id(session, launch)
            if existing is not None:
                return existing, False
            validate_collection_parent(session, launch)

        try:
            with self.database.session() as session:
                claim_subscription(session, launch)
                job_id = insert_collection_job(session, launch)
        except IntegrityError:
            winner = self._idempotent_replay_job_id(launch)
            if winner is None:
                raise
            return winner, False
        except CollectionJobError as exc:
            if exc.code != "collection_subscription_claim_lost":
                raise
            winner = self._idempotent_replay_job_id(launch)
            if winner is None:
                raise
            return winner, False
        else:
            return job_id, True

    def job_concurrency(self, job_id: str) -> int:
        with self.database.session() as session:
            job = session.get(MarketDataCollectionJob, job_id)
            return max(
                MIN_COLLECTION_CONCURRENCY,
                min(
                    int(job.max_concurrency if job else DEFAULT_COLLECTION_CONCURRENCY),
                    MAX_COLLECTION_CONCURRENCY,
                ),
            )


def acquire_equity_lock(session: Session, job_id: str) -> bool:
    """Take a portable write lock only for an equity collection job."""

    locked = session.execute(
        update(MarketDataCollectionJob)
        .where(
            MarketDataCollectionJob.id == job_id,
            MarketDataCollectionJob.job_type.in_(EQUITY_COLLECTION_JOB_TYPES),
        )
        .values(updated_at=MarketDataCollectionJob.updated_at)
    )
    return cast(CursorResult[tuple[()]], locked).rowcount == 1


def lock_equity_job(session: Session, job_id: str) -> MarketDataCollectionJob | None:
    """Refresh any state already loaded by this session before the write lock."""
    if not acquire_equity_lock(session, job_id):
        return None
    job = session.get(MarketDataCollectionJob, job_id)
    if job is not None:
        session.refresh(job)
    return job


def owned_job(
    session: Session,
    job_id: str,
    *,
    tenant_id: str,
    user_id: str,
    lock: bool = False,
) -> MarketDataCollectionJob:
    job = (
        lock_equity_job(session, job_id)
        if lock
        else session.get(MarketDataCollectionJob, job_id)
    )
    if (
        job is None
        or job.tenant_id != tenant_id
        or job.user_id != user_id
        or job.job_type not in EQUITY_COLLECTION_JOB_TYPES
    ):
        raise CollectionJobError(
            "collection_job_not_found", "未找到采集任务", status_code=404
        )
    return job


def set_job_progress(
    job: MarketDataCollectionJob,
    tasks: list[MarketDataCollectionTask],
) -> ArchiveProgress | None:
    counts: dict[str, int] = defaultdict(int)
    for task in tasks:
        counts[task.status] += 1
    finished = [
        task.id for task in tasks if task.status in TERMINAL_COLLECTION_STATUSES
    ]
    progress = CollectionJobProgress.from_db(job.progress_json)
    settled = progress.equity_settlement(completed=len(finished), total=len(tasks), by_status=dict(counts))
    job.progress_json = settled.to_db()
    checkpoint = parse_record(job.checkpoint_json)
    checkpoint["finished_task_ids"] = finished
    job.checkpoint_json = checkpoint
    return settled.research_archive
