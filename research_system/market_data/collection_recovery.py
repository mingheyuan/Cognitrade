"""Claim, settle and interrupt explicit Agent recovery for equity collection jobs."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from threading import Event, RLock
from typing import Any, TypedDict, cast

from sqlalchemy import select

from research_system.common.records import parse_record, parse_values
from research_system.common.timeutil import timestamp_iso
from research_system.market_data.collection_leases import (
    COLLECTION_LEASE_DURATION,
    CollectionLeases,
)
from research_system.market_data.collection_store import acquire_equity_lock
from research_system.market_data.models import (
    MarketDataCollectionJob,
    MarketDataCollectionTask,
)
from research_system.persistence.database import StrategyDatabase


class RecoveryState(TypedDict, total=False):
    status: str
    requested_at: str | None
    requested_by: str | None
    started_at: str
    attempt: int
    failed: int
    lease_owner: str | None
    lease_until: str | None
    message: str


@dataclass
class RecoveryCheckpoint:
    values: dict[str, object]
    previous: RecoveryState

    @classmethod
    def from_db(cls, job: MarketDataCollectionJob) -> RecoveryCheckpoint:
        checkpoint = parse_record(job.checkpoint_json)
        previous = cast(RecoveryState, parse_record(checkpoint.get("agent_recovery")))
        return cls(checkpoint, previous)

    def cancel(self, now: datetime) -> None:
        self.values["agent_recovery"] = {
            **self.previous,
            "status": "cancelled",
            "lease_owner": None,
            "lease_until": None,
            "completed_at": timestamp_iso(now),
            "message": "Agent 缺口补采已取消；草稿 Snapshot 保持不变",
        }
        self.values["publication"] = {
            "status": "blocked",
            "error_code": "agent_recovery_cancelled",
            "error_message": "Agent 补采已取消，可重新启动补采或重新采集后再冻结",
            "updated_at": timestamp_iso(now),
        }

    def fail(self, error_code: str, now: datetime) -> None:
        self.values["agent_recovery"] = {
            **self.previous,
            "status": "failed",
            "lease_owner": None,
            "lease_until": None,
            "completed_at": timestamp_iso(now),
            "failed": max(int(self.previous.get("failed") or 0), 1),
            "error_code": str(error_code),
            "message": "Agent 补采未完成，可稍后重试；详细上游文本未持久化",
        }
        self.values["publication"] = {
            "status": "blocked",
            "error_code": "agent_recovery_failed",
            "error_message": "Agent 补采未完成，不能冻结",
            "updated_at": timestamp_iso(now),
        }

    def parse_recovery_result(
        self, result: Mapping[str, Any], *, started_at: datetime, completed_at: datetime,
    ) -> None:
        provider = parse_record(result.get("provider_recovery"))
        attempted = int(provider.get("attempted_dimensions") or 0)
        persisted = int(provider.get("persisted_snapshot_count") or 0)
        failures = len(parse_values(provider.get("failures")))
        historical = bool(result.get("historical_only"))
        self.values["agent_recovery"] = {
            "status": "succeeded",
            "requested_at": self.previous.get("requested_at"),
            "requested_by": self.previous.get("requested_by"),
            "attempt": int(self.previous.get("attempt") or 1),
            "started_at": timestamp_iso(started_at),
            "completed_at": timestamp_iso(completed_at),
            "lease_owner": None,
            "lease_until": None,
            "attempted": int(result.get("attempted") or 0) + attempted,
            "succeeded": int(result.get("succeeded") or 0) + persisted,
            "failed": int(result.get("failed") or 0) + failures,
            "persisted_snapshot_count": int(result.get("persisted_snapshot_count") or 0) + persisted,
            "coverage": parse_values(result.get("coverage")),
            "stages": parse_record(result.get("stages")),
            "provider_recovery": {
                "attempted_dimensions": attempted,
                "persisted_snapshot_count": persisted,
                "failure_count": failures,
            },
            "historical_only": historical,
            "disclosure": result.get("disclosure"),
            "message": (
                "历史截面不可使用当前网络证据补采；已保留并披露降级数据"
                if historical else "Agent 补采完成；请核对新的冻结候选"
            ),
        }
        self.values["publication"] = {
            "status": "blocked",
            "error_code": "publication_candidate_recomputing",
            "error_message": "正在根据补采结果重新计算冻结候选",
            "updated_at": timestamp_iso(completed_at),
        }


@dataclass
class CollectionRecovery:
    database: StrategyDatabase
    leases: CollectionLeases
    lock: RLock

    def claim(self, job_id: str, worker_id: str, started_at: datetime) -> tuple[str, ...] | None:
        with self.lock, self.database.session() as session:
            if not acquire_equity_lock(session, job_id):
                return None
            job = session.get(MarketDataCollectionJob, job_id)
            if job is None:
                return None
            checkpoint = RecoveryCheckpoint.from_db(job)
            recovery = checkpoint.previous
            if recovery.get("status") != "queued":
                return None
            # Explicit recovery owns the job's task set at claim, independently of narrowed retry waves.
            task_ids = tuple(session.scalars(
                select(MarketDataCollectionTask.id).where(MarketDataCollectionTask.job_id == job_id)
            ))
            recovery.update({
                "status": "running",
                "started_at": timestamp_iso(started_at),
                "attempt": int(recovery.get("attempt") or 0) + 1,
                "lease_owner": worker_id,
                "lease_until": timestamp_iso(started_at + COLLECTION_LEASE_DURATION),
                "message": "正在按 UZI 自查问题执行 provider、WebSearch、MX 与浏览器补采",
            })
            checkpoint.values["agent_recovery"] = recovery
            job.checkpoint_json = checkpoint.values
            job.updated_at = started_at
            return task_ids

    def complete_locked(
        self, job_id: str, worker_id: str, cancellation: Event, result: Mapping[str, Any],
        *, started_at: datetime, completed_at: datetime,
    ) -> bool:
        """Return whether the caller should refresh the candidate before releasing its lock."""
        with self.database.session() as session:
            if not self.leases.fence_agent_worker(session, job_id, worker_id):
                return False
            job = session.get(MarketDataCollectionJob, job_id)
            if job is None:
                return False
            checkpoint = RecoveryCheckpoint.from_db(job)
            # Another process may have requested cancellation during the provider call.
            cancelled = bool(
                cancellation.is_set()
                or checkpoint.previous.get("status") == "cancelling"
                or job.cancel_requested
            )
            checkpoint.values.pop("publication_candidate", None)
            if cancelled:
                checkpoint.cancel(completed_at)
            else:
                checkpoint.parse_recovery_result(result, started_at=started_at, completed_at=completed_at)
            job.checkpoint_json = checkpoint.values
            # Advance the evaluation anchor so this wave's new snapshots can be proposed.
            job.completed_at = completed_at
            job.updated_at = completed_at
            return not cancelled

    def record_interruption(self, job_id: str, error_code: str | None, *, worker_id: str) -> None:
        now = datetime.now(UTC)
        with self.lock, self.database.session() as session:
            if not self.leases.fence_agent_worker(session, job_id, worker_id):
                return
            job = session.get(MarketDataCollectionJob, job_id, with_for_update=True)
            if job is None:
                return
            checkpoint = RecoveryCheckpoint.from_db(job)
            checkpoint.values.pop("publication_candidate", None)
            if error_code is None or checkpoint.previous.get("status") == "cancelling" or job.cancel_requested:
                checkpoint.cancel(now)
            else:
                checkpoint.fail(error_code, now)
            job.checkpoint_json = checkpoint.values
            job.updated_at = now
