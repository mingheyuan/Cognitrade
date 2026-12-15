"""Compact collection job listings with tenant-scoped fund children."""

from __future__ import annotations

from collections import Counter, defaultdict
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import date
from typing import Any, Protocol

from sqlalchemy import select
from sqlalchemy.orm import Session

from research_system.common.timeutil import to_iso
from research_system.contracts.collection_jobs import CollectionJobProgress
from research_system.market_data.collection_jobs import EQUITY_COLLECTION_JOB_TYPES
from research_system.market_data.collection_queries import (
    TERMINAL_COLLECTION_STATUSES,
    load_daily_results,
)
from research_system.market_data.dimension_contracts import DimensionRegistry
from research_system.market_data.fund_collection_jobs import (
    FUND_HOLDING_JOB_TYPE,
    parse_agent_recovery,
    parse_fund_checkpoint,
    parse_job_scope,
)
from research_system.market_data.fund_collection_publication import parse_publication
from research_system.market_data.fund_collection_recovery import parse_holdings
from research_system.market_data.fund_collection_results import parse_child_ids
from research_system.market_data.job_diagnostics import (
    fund_gap_dimensions,
    project_fund_parent_status,
    summarize_fund_portfolio,
    summarize_tasks,
)
from research_system.market_data.models import (
    MarketDataCollectionJob,
    MarketDataCollectionTask,
    MarketDataCollectionTaskResult,
)
from research_system.market_data.service_inputs import parse_market_date

ScopeCache = dict[tuple[str, str, str, date, str], set[str]]


class ProjectPageGaps(Protocol):
    def __call__(
        self,
        session: Session,
        job: MarketDataCollectionJob,
        checkpoint: Mapping[str, object],
        *,
        registry: DimensionRegistry,
        scope_cache: ScopeCache,
    ) -> Mapping[str, Any]: ...


def job_contains_symbol(job: MarketDataCollectionJob, requested: str) -> bool:
    requested_base = requested.split(".", 1)[0]
    for raw_symbol in job.symbols_json or []:
        candidate = str(raw_symbol or "").strip().upper()
        if candidate == requested or candidate.split(".", 1)[0] == requested_base:
            return True
    return False


@dataclass(frozen=True)
class CollectionJobList:
    tenant_id: str
    user_id: str
    limit: int
    offset: int
    symbol: str
    asset_family: str
    as_of_date: object
    status: object

    @classmethod
    def from_request(cls, request: Mapping[str, Any]) -> CollectionJobList:
        return cls(
            tenant_id=str(request["tenant_id"]),
            user_id=str(request["user_id"]),
            limit=max(1, min(int(request.get("limit", 50)), 200)),
            offset=max(0, int(request.get("offset", 0))),
            symbol=str(request.get("symbol") or "").strip().upper(),
            asset_family=str(request.get("asset_family") or "").strip().lower(),
            as_of_date=request.get("as_of_date"),
            status=request.get("status"),
        )

    def _primary_rows(self, session: Session) -> list[MarketDataCollectionJob]:
        filters = [
            MarketDataCollectionJob.tenant_id == self.tenant_id,
            MarketDataCollectionJob.user_id == self.user_id,
        ]
        if self.status:
            filters.append(MarketDataCollectionJob.status == str(self.status))
        if self.as_of_date is not None:
            resolved_date = parse_market_date(self.as_of_date)
            filters.extend(
                (
                    MarketDataCollectionJob.start_date <= resolved_date,
                    MarketDataCollectionJob.end_date >= resolved_date,
                )
            )
        if self.asset_family == "fund":
            filters.extend(
                (
                    MarketDataCollectionJob.job_type == FUND_HOLDING_JOB_TYPE,
                    MarketDataCollectionJob.parent_job_id.is_(None),
                )
            )
        elif self.asset_family == "equity":
            filters.append(
                MarketDataCollectionJob.job_type.in_(EQUITY_COLLECTION_JOB_TYPES)
            )
        rows = list(
            session.scalars(
                select(MarketDataCollectionJob)
                .where(*filters)
                .order_by(MarketDataCollectionJob.created_at.desc())
            )
        )
        if self.symbol:
            rows = [row for row in rows if job_contains_symbol(row, self.symbol)]
        return rows

    def read(
        self,
        session: Session,
        registry: DimensionRegistry,
        project_gaps: ProjectPageGaps,
    ) -> dict[str, object]:
        primary = self._primary_rows(session)
        rows = primary[self.offset : self.offset + self.limit]
        # Only the selected parents count toward pagination. Their children are
        # included even when the children's status differs from the filter.
        if self.asset_family == "fund" and rows:
            rows.extend(
                session.scalars(
                    select(MarketDataCollectionJob)
                    .where(
                        MarketDataCollectionJob.tenant_id == self.tenant_id,
                        MarketDataCollectionJob.user_id == self.user_id,
                        MarketDataCollectionJob.parent_job_id.in_([r.id for r in rows]),
                        MarketDataCollectionJob.job_type.in_(
                            EQUITY_COLLECTION_JOB_TYPES
                        ),
                    )
                    .order_by(MarketDataCollectionJob.created_at.desc())
                )
            )
        index = _JobTasks.load(session, rows)
        scope_cache: ScopeCache = {}
        items = []
        for row in rows:
            checkpoint: Mapping[str, Any] = parse_fund_checkpoint(row)
            if row.job_type == FUND_HOLDING_JOB_TYPE:
                checkpoint = project_gaps(
                    session, row, checkpoint, registry=registry, scope_cache=scope_cache
                )
            items.append(_job_summary(row, checkpoint, index, registry))
        return {
            "items": items,
            "total_count": len(primary),
            "limit": self.limit,
            "offset": self.offset,
        }


@dataclass(frozen=True)
class _JobTasks:
    tasks: defaultdict[str, list[MarketDataCollectionTask]]
    children: defaultdict[str, list[MarketDataCollectionJob]]
    counts: defaultdict[str, Counter[str]]
    latest: dict[str, MarketDataCollectionTaskResult]

    @classmethod
    def load(
        cls, session: Session, rows: Sequence[MarketDataCollectionJob]
    ) -> _JobTasks:
        tasks = (
            list(
                session.scalars(
                    select(MarketDataCollectionTask)
                    .where(MarketDataCollectionTask.job_id.in_([r.id for r in rows]))
                    .order_by(
                        MarketDataCollectionTask.job_id,
                        MarketDataCollectionTask.symbol,
                        MarketDataCollectionTask.dimension,
                    )
                )
            )
            if rows
            else []
        )
        grouped: defaultdict[str, list[MarketDataCollectionTask]] = defaultdict(list)
        for task in tasks:
            grouped[task.job_id].append(task)
        children: defaultdict[str, list[MarketDataCollectionJob]] = defaultdict(list)
        for row in rows:
            if row.parent_job_id:
                children[row.parent_job_id].append(row)
        job_ids = {task.id: task.job_id for task in tasks}
        counts: defaultdict[str, Counter[str]] = defaultdict(Counter)
        latest = {}
        for task_id, daily in load_daily_results(session, tasks).items():
            # The task rollup counts every day, the portfolio uses only the final day.
            latest[task_id] = daily[-1]
            job_id = job_ids[task_id]
            if job_id:
                counts[job_id].update(row.status for row in daily)
        return cls(grouped, children, counts, latest)


def _resolution_summary(counts: Counter[str]) -> dict[str, object]:
    return {
        "total": sum(counts.values()),
        "strict": counts["succeeded"],
        "degraded": counts["degraded"],
        "skipped": counts["skipped"],
        "failed": counts["failed"] + counts["data_gap"],
        "by_status": dict(counts),
    }


def _parse_profile_dependencies(checkpoint: Mapping[str, Any]) -> dict[str, object]:
    publication = checkpoint.get("publication")
    if isinstance(publication, Mapping) and isinstance(
        publication.get("company_profile_dependencies"), Mapping
    ):
        return {
            "company_profile_dependencies": publication["company_profile_dependencies"]
        }
    return {}


def _expanded_holdings(
    checkpoint: Mapping[str, Any], children: list[MarketDataCollectionTask], fund: bool
) -> list[dict[str, object]]:
    missing = fund_gap_dimensions(checkpoint, child_tasks=children) if fund else {}
    return [
        {
            **holding,
            "missing_dimensions": list(
                missing.get(str(holding.get("symbol") or "").upper(), [])
            ),
        }
        for holding in parse_holdings(checkpoint)
    ]


def _job_summary(
    job: MarketDataCollectionJob,
    checkpoint: Mapping[str, Any],
    index: _JobTasks,
    registry: DimensionRegistry,
) -> dict[str, object]:
    fund = job.job_type == FUND_HOLDING_JOB_TYPE
    compact_checkpoint = (
        {
            "parent_bundle_id": checkpoint.get("parent_bundle_id"),
            "parent_bundle_hash": checkpoint.get("parent_bundle_hash"),
            "agent_recovery": checkpoint.get("agent_recovery"),
        }
        if fund
        else {"agent_recovery": checkpoint.get("agent_recovery")}
    )
    task_summary = summarize_tasks(index.tasks[job.id])
    task_summary["by_error_code"] = []
    task_summary["by_dimension"] = []
    child_tasks = [
        task for child in index.children[job.id] for task in index.tasks[child.id]
    ]
    expanded = _expanded_holdings(checkpoint, child_tasks, fund)
    status = (
        project_fund_parent_status(
            status=job.status, checkpoint=checkpoint, child_tasks=child_tasks
        )
        if fund
        else job.status
    )
    symbols, dimensions = parse_job_scope(job)
    payload: dict[str, object] = {
        "id": job.id,
        "job_id": job.id,
        "job_type": job.job_type,
        "origin": job.origin,
        "subscription_id": job.subscription_id,
        "parent_job_id": job.parent_job_id,
        "mode": job.mode,
        "status": status,
        "asset_family": "fund" if fund else "equity",
        "top_n": 10 if fund else None,
        "symbols": symbols,
        "dimensions": dimensions,
        "start_date": job.start_date.isoformat(),
        "end_date": job.end_date.isoformat(),
        "max_concurrency": int(job.max_concurrency),
        "publish_when_complete": bool(job.publish_when_complete),
        "scoped_retry_supported": True,
        "progress": CollectionJobProgress.from_db(job.progress_json).public_payload(),
        "checkpoint": compact_checkpoint,
        "agent_recovery": checkpoint.get("agent_recovery"),
        **_list_publication_fields(job, checkpoint),
        **_parse_profile_dependencies(checkpoint),
        "cancel_requested": bool(job.cancel_requested),
        "error_summary": job.error_summary,
        "created_at": to_iso(job.created_at),
        "started_at": to_iso(job.started_at),
        "completed_at": to_iso(job.completed_at),
        "expanded_holdings": expanded if fund else [],
        "child_collection_job_ids": parse_child_ids(checkpoint) if fund else [],
        "task_summary": task_summary,
        "resolution_summary": _resolution_summary(index.counts[job.id]),
        # The single job query returns the full tasks.
        "tasks": [],
    }
    if fund:
        payload["portfolio_summary"] = summarize_fund_portfolio(
            checkpoint=checkpoint,
            child_tasks=child_tasks,
            child_results=[
                index.latest[t.id] for t in child_tasks if t.id in index.latest
            ],
            dimensions_per_holding=len(registry.dimension_ids),
            dimension_ids=registry.dimension_ids,
            top_n=10,
        )
    return payload


def _list_publication_fields(
    job: MarketDataCollectionJob,
    checkpoint: Mapping[str, Any],
) -> dict[str, object]:
    publication = parse_publication(checkpoint)
    candidate = checkpoint.get("publication_candidate")
    recovery = parse_agent_recovery(checkpoint)
    if publication.get("status") == "published":
        return {
            "publication_status": "published",
            "freeze_status": "frozen",
            "can_confirm_freeze": False,
            "publication_candidate": candidate,
        }
    # The compact list historically treats cancelling differently from job details.
    if recovery.get("status") in {"queued", "running"}:
        return {
            "publication_status": "recovering",
            "freeze_status": "awaiting_recovery",
            "can_confirm_freeze": False,
            "publication_candidate": None,
        }
    if job.status not in TERMINAL_COLLECTION_STATUSES:
        return {
            "publication_status": "collecting",
            "freeze_status": "collecting",
            "can_confirm_freeze": False,
            "publication_candidate": candidate,
        }
    if candidate:
        return {
            "publication_status": "pending_confirmation",
            "freeze_status": "ready_degraded" if candidate.get("degraded") else "ready",
            "can_confirm_freeze": True,
            "publication_candidate": candidate,
        }
    return {
        "publication_status": "blocked",
        "freeze_status": "blocked",
        "can_confirm_freeze": False,
        "publication_candidate": None,
    }
