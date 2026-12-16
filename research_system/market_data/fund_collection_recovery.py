"""Recover holdings sequentially, then re-evaluate the whole portfolio in one transaction."""

from __future__ import annotations

from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass
from datetime import date, datetime
from threading import Event
from time import monotonic
from typing import TYPE_CHECKING, Any

from sqlalchemy.orm import Session

from research_system.common.failures import record_runtime_failure
from research_system.common.records import parse_record, parse_values
from research_system.common.timeutil import timestamp_iso
from research_system.contracts.collection_jobs import (
    CollectionJobProgress,
    CollectionJobRequest,
)
from research_system.market_data import fund_collection_leases
from research_system.market_data.collection_publication import parse_freeze_time
from research_system.market_data.contracts import CollectionStatus
from research_system.market_data.fund_collection_jobs import (
    FUND_HOLDING_JOB_TYPE,
    lock_fund_job,
    parent_task,
    parse_agent_recovery,
    parse_fund_checkpoint,
)
from research_system.market_data.fund_collection_leases import FundRecoveryLease
from research_system.market_data.fund_collection_publication import (
    FundCollectionPublication,
    parse_task_checkpoint,
)
from research_system.market_data.fund_collection_results import upsert_fund_result
from research_system.market_data.models import (
    MarketDataCollectionJob,
    MarketDataCollectionTask,
)
from research_system.persistence.database import StrategyDatabase
from research_system.runtime.core.id_utils import generate_ulid

if TYPE_CHECKING:
    from research_system.market_data.collection import MarketDataCollectionCoordinator


class _FundAgentRecoveryLeaseLost(RuntimeError):
    """Stop an obsolete recovery worker without mutating durable state."""


@dataclass
class RecoveryWave:
    lease: FundRecoveryLease
    started_at: datetime
    original_start: datetime
    resumed: bool
    children: list[Mapping[str, Any]]


@dataclass
class PortfolioState:
    holdings: list[Mapping[str, Any]]
    remaining: dict[str, list[str]]
    completed_count: int

    @property
    def complete(self) -> bool:
        return len(self.holdings) == 10 and self.completed_count == 10

    def update_checkpoint(self, checkpoint: dict[str, object]) -> None:
        checkpoint["holdings"] = [
            {
                **holding,
                "missing_dimensions": list(self.remaining.get(str(holding.get("symbol") or ""), [])),
            }
            for holding in self.holdings
        ]
        checkpoint["child_missing_by_symbol"] = {
            symbol: dimensions for symbol, dimensions in self.remaining.items() if dimensions
        }
        checkpoint["child_complete_count"] = self.completed_count
        checkpoint["child_total_count"] = len(self.holdings)


def parse_saved_children(recovery: Mapping[str, Any]) -> list[Mapping[str, Any]]:
    return [
        dict(item)
        for item in parse_values(recovery.get("children"))
        if isinstance(item, Mapping) and str(item.get("job_id") or "").strip()
    ]


def parse_attempt(recovery: Mapping[str, Any], default: int) -> int:
    return int(recovery.get("attempt") or default)


def claim_wave(lease: FundRecoveryLease, started_at: datetime) -> RecoveryWave | None:
    with lease.database.session() as session:
        job = lock_fund_job(session, lease.job_id)
        if job is None:
            return None
        checkpoint = parse_fund_checkpoint(job)
        recovery = parse_agent_recovery(checkpoint)
        if recovery.get("status") != "queued":
            return None
        children = parse_saved_children(recovery)
        resumed = bool(recovery.get("resumed_at"))
        original_start = parse_freeze_time(recovery.get("started_at"), fallback=started_at)
        attempt = parse_attempt(recovery, 0)
        recovery.update(
            status="running",
            started_at=timestamp_iso(original_start),
            attempt=max(attempt, 1) if resumed else attempt + 1,
            lease_owner=lease.owner,
            lease_until=timestamp_iso(lease.until),
            children=children,
            message="正在逐只补采前十大持仓的 UZI 数据缺口",
        )
        checkpoint["agent_recovery"] = recovery
        job.checkpoint_json = checkpoint
        job.updated_at = started_at
    return RecoveryWave(lease, started_at, original_start, resumed, children)


def parse_child_summary(
    child_id: str,
    child: Mapping[str, Any],
) -> dict[str, object]:
    recovery = parse_record(child.get("agent_recovery"))
    return {
        "job_id": child_id,
        "symbol": next(iter(child.get("symbols") or []), None),
        "status": recovery.get("status") or "unknown",
        "attempted": int(recovery.get("attempted") or 0),
        "succeeded": int(recovery.get("succeeded") or 0),
        "failed": int(recovery.get("failed") or 0),
        "completed_at": recovery.get("completed_at"),
    }


def child_completed_in_wave(
    child: Mapping[str, Any],
    *,
    started_at: datetime,
) -> bool:
    recovery = parse_agent_recovery(child)
    if recovery.get("status") in {"queued", "running", "cancelling", None}:
        return False
    completed_at = recovery.get("completed_at")
    if not completed_at:
        return False
    return parse_freeze_time(completed_at, fallback=None) >= started_at


def record_cancelled_wave(
    job: MarketDataCollectionJob,
    wave: RecoveryWave,
    checkpoint: dict[str, object],
    previous: Mapping[str, object],
    completed_at: datetime,
) -> None:
    wave.lease.cancellation.set()
    checkpoint.pop("publication_candidate", None)
    checkpoint["agent_recovery"] = {
        **previous,
        "status": "cancelled",
        "lease_owner": None,
        "lease_until": None,
        "completed_at": timestamp_iso(completed_at),
        "children": wave.children,
        "message": "组合 Agent 缺口补采已取消；已落库 Snapshot 保持不变",
    }
    checkpoint["publication"] = {
        "status": "blocked",
        "error_code": "agent_recovery_cancelled",
        "error_message": "组合补采已取消，可重新启动补采或重新采集后再冻结",
        "updated_at": timestamp_iso(completed_at),
    }
    job.checkpoint_json = checkpoint
    job.updated_at = completed_at


def record_wave_summary(
    wave: RecoveryWave,
    checkpoint: dict[str, object],
    previous: Mapping[str, object],
    completed_at: datetime,
    failure_count: int,
) -> None:
    cancellation = wave.lease.cancellation
    checkpoint.pop("publication_candidate", None)
    checkpoint["agent_recovery"] = {
        "status": (
            "cancelled" if cancellation.is_set() else "partial" if failure_count else "succeeded"
        ),
        "requested_at": previous.get("requested_at"),
        "requested_by": previous.get("requested_by"),
        "attempt": parse_attempt(previous, 1),
        "started_at": timestamp_iso(wave.started_at),
        "completed_at": timestamp_iso(completed_at),
        "lease_owner": None,
        "lease_until": None,
        "attempted": sum(int(row.get("attempted") or 0) for row in wave.children),
        "succeeded": sum(int(row.get("succeeded") or 0) for row in wave.children),
        "failed": failure_count,
        "child_count": len(wave.children),
        "children": wave.children,
        "message": (
            "Agent 补采已取消"
            if cancellation.is_set()
            else "前十大持仓 Agent 补采完成，请核对组合冻结候选"
        ),
    }


def parse_snapshot_reference(
    checkpoint: Mapping[str, object], task: MarketDataCollectionTask
) -> str | None:
    saved = checkpoint.get("parent_snapshot_id") or parse_task_checkpoint(task).get("parent_snapshot_id")
    return str(saved or "") or None


def record_portfolio_result(
    session: Session,
    job: MarketDataCollectionJob,
    state: PortfolioState,
    completed_at: datetime,
    local_today: Callable[[], date],
) -> None:
    portfolio_complete = state.complete
    completed_count = state.completed_count
    holdings = state.holdings
    final_status = (
        CollectionStatus.SUCCEEDED.value if portfolio_complete else CollectionStatus.PARTIAL.value
    )
    job.status = final_status
    job.progress_json = CollectionJobProgress(
        completed=1,
        total=1,
        by_status={final_status: 1},
        child_complete=completed_count,
        child_total=len(holdings),
    ).to_db()
    job.error_summary = None if portfolio_complete else "fund_child_collection_incomplete"
    task = parent_task(session, job.id)
    task.status = final_status
    task.retryable = bool(
        not portfolio_complete
        and job.start_date == local_today()
        and task.attempt_count < task.max_attempts
    )
    task.last_error_code = None if portfolio_complete else "fund_child_collection_incomplete"
    task.last_error_message = None if portfolio_complete else "一个或多个持仓股票仍缺少报告所需行情维度"
    task.next_retry_at = None
    task.updated_at = completed_at
    task.completed_at = completed_at
    upsert_fund_result(
        session,
        task=task,
        as_of_date=job.start_date,
        attempt=max(int(task.attempt_count), 1),
        status="succeeded" if portfolio_complete else "partial",
        provider_status=(
            "fund_and_children_ready_after_agent"
            if portfolio_complete
            else "fund_ready_child_gaps_after_agent"
        ),
        snapshot_id=parse_snapshot_reference(job.checkpoint_json, task),
        metrics={
            "child_complete_count": completed_count,
            "child_total_count": len(holdings),
            "agent_recovery": True,
        },
        error_code=task.last_error_code,
        error_message=task.last_error_message,
        retryable=task.retryable,
        started_at=job.started_at,
        completed_at=completed_at,
    )


def record_failed_wave(lease: FundRecoveryLease, exc: Exception) -> None:
    if lease.cancel_requested():
        lease.cancel()
        return
    now = lease.collection_time()
    with lease.database.session() as session:
        job = lock_fund_job(session, lease.job_id)
        if job is None:
            return
        checkpoint = parse_fund_checkpoint(job)
        previous: Mapping[str, Any] = parse_agent_recovery(checkpoint)
        if previous.get("status") != "running" or not lease.owns_recovery(previous, now):
            return
        checkpoint.pop("publication_candidate", None)
        checkpoint["agent_recovery"] = {
            **previous,
            "status": "failed",
            "lease_owner": None,
            "lease_until": None,
            "completed_at": timestamp_iso(now),
            "failed": max(int(previous.get("failed") or 0), 1),
            "error_code": exc.__class__.__name__,
            "message": "组合 Agent 补采未完成，可稍后重试",
        }
        job.checkpoint_json = checkpoint
        job.updated_at = now


def parse_holdings(checkpoint: Mapping[str, Any]) -> list[Mapping[str, Any]]:
    return parse_values(checkpoint.get("holdings"))


@dataclass
class FundCollectionRecovery:
    database: StrategyDatabase
    equity_collection: MarketDataCollectionCoordinator
    publication: FundCollectionPublication
    collection_time: Callable[[], datetime]
    local_today: Callable[[], date]
    missing_dimensions: Callable[[str, date, list[str]], list[str]]
    resume_children: Callable[[Iterable[str]], int]

    def run_recovery(
        self,
        job_id: str,
        tenant_id: str,
        user_id: str,
        actor_id: str,
        child_ids: list[str],
        cancellation: Event,
    ) -> None:
        started_at = self.collection_time()
        worker_id = f"fund-holding-agent:{generate_ulid()}"
        lease = FundRecoveryLease(
            self.database,
            self.collection_time,
            job_id,
            worker_id,
            cancellation,
            started_at + fund_collection_leases.LEASE_DURATION,
        )
        if cancellation.is_set():
            return
        try:
            wave = claim_wave(lease, started_at)
            if wave is None:
                return
            if not self.recover_children(wave, child_ids, tenant_id, user_id, actor_id):
                return
            if lease.cancel_requested():
                lease.cancel()
                return
            if lease.maintain():
                self.complete_wave(wave)
        except _FundAgentRecoveryLeaseLost as exc:
            # A newer worker owns the checkpoint. The old worker must not write a terminal state.
            record_runtime_failure("fund.recovery_lease_lost", exc)
        except Exception as exc:  # noqa: BLE001 - parent worker boundary
            record_runtime_failure("fund.recovery_worker", exc)
            record_failed_wave(lease, exc)

    def recover_children(
        self,
        wave: RecoveryWave,
        child_ids: list[str],
        tenant_id: str,
        user_id: str,
        actor_id: str,
    ) -> bool:
        lease = wave.lease
        completed = {str(item["job_id"]) for item in wave.children}
        for child_id in child_ids:
            if child_id in completed:
                continue
            if lease.cancel_requested():
                lease.cancel()
                return False
            if not lease.maintain():
                return False
            try:
                child: Mapping[str, Any] = self.equity_collection.get_job(
                    child_id, tenant_id=tenant_id, user_id=user_id,
                )
                if not (wave.resumed and child_completed_in_wave(child, started_at=wave.original_start)):
                    self.equity_collection.start_agent_recovery(
                        child_id,
                        tenant_id=tenant_id,
                        user_id=user_id,
                        actor_id=actor_id,
                    )
                    child = self.wait_for_child(
                        child_id, tenant_id=tenant_id, user_id=user_id, lease=lease
                    )
                wave.children.append(parse_child_summary(child_id, child))
            except _FundAgentRecoveryLeaseLost:
                raise
            except Exception as exc:  # noqa: BLE001 - isolate one holding and redact details
                record_runtime_failure("fund.recover_holding", exc)
                wave.children.append(
                    {
                        "job_id": child_id,
                        "status": "failed",
                        "attempted": 0,
                        "succeeded": 0,
                        "failed": 1,
                        "error_code": exc.__class__.__name__,
                    }
                )
            completed.add(child_id)
            if not lease.persist_children(wave.children):
                lease.cancel()
                return False
        return True

    def complete_wave(self, wave: RecoveryWave) -> None:
        lease = wave.lease
        completed_at = self.collection_time()
        state = self.portfolio_state(lease.job_id)
        failure_count = sum(
            max(int(row.get("failed") or 0), 0 if row.get("status") == "succeeded" else 1)
            for row in wave.children
        )
        with self.database.session() as session:
            job = lock_fund_job(session, lease.job_id)
            if job is None:
                return
            checkpoint = parse_fund_checkpoint(job)
            previous = parse_agent_recovery(checkpoint)
            if not lease.owns_recovery(previous, completed_at):
                return
            if job.cancel_requested or previous.get("status") == "cancelling":
                record_cancelled_wave(job, wave, checkpoint, previous, completed_at)
                return
            record_wave_summary(wave, checkpoint, previous, completed_at, failure_count)
            if state is not None:
                state.update_checkpoint(checkpoint)
            checkpoint["publication"] = {
                "status": "blocked",
                "error_code": "publication_candidate_recomputing",
                "error_message": "正在根据补采结果重新计算组合冻结候选",
                "updated_at": timestamp_iso(completed_at),
            }
            job.checkpoint_json = checkpoint
            # Snapshots recovered during this wave were not available at the original run cutoff.
            job.completed_at = completed_at
            job.updated_at = completed_at
            if state is not None:
                record_portfolio_result(session, job, state, completed_at, self.local_today)
            if not lease.cancellation.is_set():
                self.publication.recompute_candidate(session, job)

    def wait_for_child(
        self,
        job_id: str,
        *,
        tenant_id: str,
        user_id: str,
        lease: FundRecoveryLease,
        timeout_seconds: float = 7_200,
    ) -> Mapping[str, Any]:
        """Wait on durable child state instead of a process-local Future."""

        deadline = monotonic() + max(float(timeout_seconds), 1.0)
        renew_at = monotonic() + min(
            fund_collection_leases.RENEW_INTERVAL_SECONDS,
            max(
                (lease.until - self.collection_time()).total_seconds(),
                0.0,
            ),
        )
        while True:
            if monotonic() >= renew_at:
                if not lease.maintain():
                    raise _FundAgentRecoveryLeaseLost()
                remaining = max(
                    (lease.until - self.collection_time()).total_seconds(),
                    0.0,
                )
                renew_at = monotonic() + min(
                    fund_collection_leases.RENEW_INTERVAL_SECONDS,
                    remaining,
                )
            child = self.equity_collection.get_job(job_id, tenant_id=tenant_id, user_id=user_id)
            recovery = parse_agent_recovery(child)
            status = str(recovery.get("status") or "").lower()
            if status not in {"queued", "running", "cancelling"}:
                return child
            if status == "cancelling" or (
                status == "running"
                and fund_collection_leases.lease_expired(
                    fund_collection_leases.parse_recovery_deadline(recovery.get("lease_until")),
                    now=self.collection_time(),
                )
            ):
                self.resume_children([job_id])
            if lease.cancellation.wait(0.25):
                return child
            if monotonic() >= deadline:
                raise TimeoutError("child agent recovery durable wait timed out")

    def portfolio_state(self, job_id: str) -> PortfolioState | None:
        """Recompute the parent fund gate from current persisted child snapshots."""

        with self.database.session() as session:
            job = session.get(MarketDataCollectionJob, job_id)
            if job is None or job.job_type != FUND_HOLDING_JOB_TYPE:
                return None
            holdings = parse_holdings(parse_fund_checkpoint(job))
            request = CollectionJobRequest.from_db(job.request_json)
            dimensions = list(request.equity_dimensions or self.equity_collection.registry.dimension_ids)
            as_of_date = job.start_date
        remaining = {
            str(holding.get("symbol") or ""): self.missing_dimensions(
                str(holding.get("symbol") or ""),
                as_of_date,
                dimensions,
            )
            for holding in holdings
            if str(holding.get("symbol") or "")
        }
        completed_count = sum(not dimensions for dimensions in remaining.values())
        return PortfolioState(holdings, remaining, completed_count) if holdings else None
