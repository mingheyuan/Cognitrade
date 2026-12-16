"""Maintain durable equity and Agent recovery leases while a worker owns the job."""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from threading import Event, Thread
from typing import cast

from sqlalchemy import CursorResult, update
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

from research_system.common.failures import record_runtime_failure
from research_system.common.records import parse_record
from research_system.common.timeutil import timestamp_iso, timestamp_utc
from research_system.market_data import collection_store
from research_system.market_data.collection_jobs import EQUITY_COLLECTION_JOB_TYPES
from research_system.market_data.contracts import CollectionStatus
from research_system.market_data.models import (
    MarketDataCollectionJob,
    MarketDataCollectionTask,
)
from research_system.persistence.database import StrategyDatabase

# Long provider calls keep ownership alive through a dedicated heartbeat. A
# short lease bounds how long a crashed process can leave a task looking active.
COLLECTION_LEASE_DURATION = timedelta(minutes=3)
COLLECTION_LEASE_HEARTBEAT_SECONDS = 10.0


class LeaseSignals:
    """Keep durable cancellation distinct from ownership/lease loss."""

    def __init__(self) -> None:
        self.lost = Event()
        self.cancel_requested = Event()


def lease_expired(value: object, *, now: datetime) -> bool:
    if isinstance(value, str):
        # A stored Z denotes UTC. Python also accepts Z as a date/time separator,
        # which would give some malformed legacy checkpoints a live lease.
        normalized = value.replace("Z", "+00:00")
        try:
            resolved = datetime.fromisoformat(normalized)
        except ValueError as exc:
            # Malformed persisted deadlines cannot establish current ownership.
            record_runtime_failure("market.lease_expiry", exc)
            return True
    elif isinstance(value, datetime):
        resolved = value
    else:
        return True
    return timestamp_utc(resolved) <= now.astimezone(UTC)


class CollectionLeases:
    def __init__(self, database: StrategyDatabase) -> None:
        self.database = database

    @contextmanager
    def lease_heartbeat(
        self,
        job_id: str,
        worker_id: str,
        *,
        recovery: bool,
        lease_deadline: datetime,
    ) -> Iterator[LeaseSignals]:
        """Renew one durable worker lease until the guarded operation exits."""

        stop = Event()
        signals = LeaseSignals()
        heartbeat = Thread(
            target=self.heartbeat_lease,
            args=(job_id, worker_id, stop, signals),
            kwargs={"recovery": recovery, "lease_deadline": lease_deadline},
            name=f"market-data-lease-{job_id}",
            daemon=True,
        )
        heartbeat.start()
        try:
            yield signals
        finally:
            stop.set()
            heartbeat.join(timeout=1.0)

    def heartbeat_lease(
        self,
        job_id: str,
        worker_id: str,
        stop: Event,
        signals: LeaseSignals,
        *,
        recovery: bool,
        lease_deadline: datetime,
    ) -> None:
        renew = (
            self.renew_agent_recovery_lease
            if recovery
            else self.renew_collection_lease
        )
        deadline = timestamp_utc(lease_deadline)
        while True:
            remaining = max(
                0.0, (deadline - datetime.now(UTC)).total_seconds()
            )
            if remaining <= 0:
                signals.lost.set()
                return
            if stop.wait(min(COLLECTION_LEASE_HEARTBEAT_SECONDS, remaining)):
                return
            try:
                if renew(job_id, worker_id):
                    deadline = datetime.now(UTC) + COLLECTION_LEASE_DURATION
                    continue
            except (SQLAlchemyError, OSError, RuntimeError) as exc:  # Keep the existing lease deadline on transient database failure.
                record_runtime_failure("market.renew_lease", exc)
                if datetime.now(UTC) >= deadline:
                    signals.lost.set()
                    return
                continue
            try:
                cancelled = self._durable_worker_cancel_requested(
                    job_id, worker_id, recovery=recovery
                )
            except (SQLAlchemyError, OSError, RuntimeError) as exc:  # A failed cancellation read still loses the write lease.
                record_runtime_failure("market.cancel_check", exc)
                cancelled = False
            if cancelled:
                signals.cancel_requested.set()
            else:
                signals.lost.set()
            return

    def _durable_worker_cancel_requested(
        self, job_id: str, worker_id: str, *, recovery: bool
    ) -> bool:
        with self.database.session() as session:
            job = session.get(MarketDataCollectionJob, job_id)
            if job is None:
                return False
            if not recovery:
                return bool(job.cancel_requested or job.status == "cancelled")
            stage = parse_record(parse_record(job.checkpoint_json).get("agent_recovery"))
            return bool(
                job.cancel_requested
                or stage.get("status") in {"cancelling", "cancelled"}
                and stage.get("lease_owner") in {None, worker_id}
            )

    def renew_collection_lease(self, job_id: str, worker_id: str) -> bool:
        now = datetime.now(UTC)
        lease_until = now + COLLECTION_LEASE_DURATION
        with self.database.session() as session:
            renewed = session.execute(
                update(MarketDataCollectionJob)
                .where(
                    MarketDataCollectionJob.id == job_id,
                    MarketDataCollectionJob.job_type.in_(EQUITY_COLLECTION_JOB_TYPES),
                    MarketDataCollectionJob.status == CollectionStatus.RUNNING.value,
                    MarketDataCollectionJob.lease_owner == worker_id,
                    MarketDataCollectionJob.lease_until.is_not(None),
                    MarketDataCollectionJob.lease_until > now,
                    MarketDataCollectionJob.cancel_requested.is_(False),
                )
                .values(updated_at=now, lease_until=lease_until)
            )
            if cast(CursorResult[tuple[()]], renewed).rowcount != 1:
                return False
            session.execute(
                update(MarketDataCollectionTask)
                .where(
                    MarketDataCollectionTask.job_id == job_id,
                    MarketDataCollectionTask.status == CollectionStatus.RUNNING.value,
                    MarketDataCollectionTask.lease_owner == worker_id,
                )
                .values(updated_at=now, lease_until=lease_until)
            )
            return True

    def renew_agent_recovery_lease(self, job_id: str, worker_id: str) -> bool:
        now = datetime.now(UTC)
        with self.database.session() as session:
            job = collection_store.lock_equity_job(session, job_id)
            if job is None:
                return False
            checkpoint = parse_record(job.checkpoint_json)
            recovery = parse_record(checkpoint.get("agent_recovery"))
            if (
                recovery.get("status") != "running"
                or recovery.get("lease_owner") != worker_id
                or lease_expired(recovery.get("lease_until"), now=now)
                or job.cancel_requested
            ):
                return False
            recovery["lease_until"] = timestamp_iso(now + COLLECTION_LEASE_DURATION)
            checkpoint["agent_recovery"] = recovery
            job.checkpoint_json = checkpoint
            job.updated_at = now
            return True

    @staticmethod
    def fence_collection_worker(
        session: Session,
        job_id: str,
        worker_id: str,
        *,
        allow_cancel_requested: bool = False,
    ) -> bool:
        now = datetime.now(UTC)
        conditions = [
            MarketDataCollectionJob.id == job_id,
            MarketDataCollectionJob.job_type.in_(EQUITY_COLLECTION_JOB_TYPES),
            MarketDataCollectionJob.status == CollectionStatus.RUNNING.value,
            MarketDataCollectionJob.lease_owner == worker_id,
            MarketDataCollectionJob.lease_until.is_not(None),
            MarketDataCollectionJob.lease_until > now,
        ]
        if not allow_cancel_requested:
            conditions.append(MarketDataCollectionJob.cancel_requested.is_(False))
        owned = session.execute(
            update(MarketDataCollectionJob)
            .where(*conditions)
            .values(updated_at=MarketDataCollectionJob.updated_at)
            # SQL owns the lease comparison, including when SQLite loaded a
            # naive datetime into this session during an earlier fence check.
            .execution_options(synchronize_session=False)
        )
        return cast(CursorResult[tuple[()]], owned).rowcount == 1

    @staticmethod
    def fence_agent_worker(session: Session, job_id: str, worker_id: str) -> bool:
        job = collection_store.lock_equity_job(session, job_id)
        if job is None:
            return False
        recovery = parse_record(parse_record(job.checkpoint_json).get("agent_recovery"))
        return (
            recovery.get("lease_owner") == worker_id
            and recovery.get("status") in {"running", "cancelling"}
            and not lease_expired(
                recovery.get("lease_until"), now=datetime.now(UTC)
            )
        )
