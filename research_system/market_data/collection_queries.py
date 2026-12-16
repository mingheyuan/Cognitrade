"""Read equity collection tasks, latest observations and publication status."""

from __future__ import annotations

from collections import Counter, defaultdict
from collections.abc import Mapping, Sequence
from datetime import date
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from research_system.common.records import parse_record, parse_values
from research_system.common.timeutil import timestamp_iso
from research_system.contracts.collection_jobs import CollectionJobProgress
from research_system.market_data.contracts import CollectionStatus
from research_system.market_data.job_diagnostics import classify_collection_failure
from research_system.market_data.models import (
    MarketDataCollectionJob,
    MarketDataCollectionTask,
    MarketDataCollectionTaskResult,
    MarketDataSnapshot,
)

MIN_COLLECTION_CONCURRENCY = 1
MAX_COLLECTION_CONCURRENCY = 5
TERMINAL_COLLECTION_STATUSES = frozenset(
    {
        CollectionStatus.SUCCEEDED.value,
        CollectionStatus.PARTIAL.value,
        CollectionStatus.FAILED.value,
        CollectionStatus.CANCELLED.value,
    }
)


def parse_publication_fields(
    job: MarketDataCollectionJob,
    checkpoint: Mapping[str, Any],
) -> dict[str, object]:
    publication = parse_record(checkpoint.get("publication"))
    candidate = checkpoint.get("publication_candidate")
    recovery = parse_record(checkpoint.get("agent_recovery"))
    if publication.get("status") == "published":
        return {
            "publication_status": "published",
            "freeze_status": "frozen",
            "can_confirm_freeze": False,
            "publication_candidate": candidate,
        }
    if recovery.get("status") in {"queued", "running", "cancelling"}:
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
        degraded = bool(candidate.get("degraded"))
        return {
            "publication_status": "pending_confirmation",
            "freeze_status": "ready_degraded" if degraded else "ready",
            "can_confirm_freeze": True,
            "publication_candidate": candidate,
        }
    return {
        "publication_status": "blocked",
        "freeze_status": "blocked",
        "can_confirm_freeze": False,
        "publication_candidate": None,
    }


def load_daily_results(
    session: Session,
    tasks: Sequence[MarketDataCollectionTask],
) -> dict[str, list[MarketDataCollectionTaskResult]]:
    if not tasks:
        return {}
    rows = session.scalars(
        select(MarketDataCollectionTaskResult)
        .where(MarketDataCollectionTaskResult.task_id.in_([task.id for task in tasks]))
        .order_by(
            MarketDataCollectionTaskResult.task_id,
            MarketDataCollectionTaskResult.as_of_date,
            MarketDataCollectionTaskResult.attempt.desc(),
        )
    )
    # Attempts are newest first within each day. Keep the latest even if it failed.
    latest: dict[tuple[str, date], MarketDataCollectionTaskResult] = {}
    for row in rows:
        latest.setdefault((row.task_id, row.as_of_date), row)
    grouped: dict[str, list[MarketDataCollectionTaskResult]] = defaultdict(list)
    for result in latest.values():
        grouped[result.task_id].append(result)
    return grouped


def load_result_snapshots(
    session: Session, results: Sequence[MarketDataCollectionTaskResult]
) -> dict[str, MarketDataSnapshot]:
    ids = {row.snapshot_id for row in results if row.snapshot_id}
    if not ids:
        return {}
    snapshots = session.scalars(
        select(MarketDataSnapshot).where(MarketDataSnapshot.id.in_(ids))
    )
    return {snapshot.id: snapshot for snapshot in snapshots}


def parse_task_failure(
    task: MarketDataCollectionTask,
    result: MarketDataCollectionTaskResult | None,
    snapshot: MarketDataSnapshot | None,
    metrics: Mapping[str, Any],
) -> dict[str, object]:
    diagnostic_message = task.last_error_message
    if snapshot is not None:
        raw_payload = parse_record(snapshot.payload_json).get("raw")
        metrics = {**metrics, "raw_data_present": bool(raw_payload)}
    if not task.last_error_code and not task.last_error_message:
        return {
            "failure_kind": None,
            "failure_stage": None,
            "failure_label": None,
            "raw_data_present": bool(metrics.get("raw_data_present")),
        }
    if snapshot is not None:
        validation = parse_record(snapshot.validation_json)
        detailed_errors = parse_values(validation.get("semantic_errors"))
        if detailed_errors and diagnostic_message in {
            None,
            "",
            "collector reported data_gap",
        }:
            diagnostic_message = "; ".join(
                str(item) for item in detailed_errors if str(item).strip()
            )[:4000]
    return {
        "error_message": diagnostic_message,
        **classify_collection_failure(
            error_code=task.last_error_code,
            error_message=diagnostic_message,
            provider_status=(result.provider_status if result is not None else None),
            metrics=metrics,
        ),
    }


def parse_result_metadata(
    result: MarketDataCollectionTaskResult | None,
    metrics: Mapping[str, Any],
) -> dict[str, object]:
    return {
        "collection_outcome": metrics.get("collection_outcome"),
        "reason_code": metrics.get("reason_code"),
        "result_message": metrics.get("message"),
        "field_coverage": parse_record(metrics.get("field_coverage")),
        "source_trace": [
            dict(row)
            for row in parse_values(metrics.get("source_trace"))
            if isinstance(row, Mapping)
        ],
        "provider_status": result.provider_status if result else None,
    }


def resolution_status(
    task: MarketDataCollectionTask,
    results: Sequence[MarketDataCollectionTaskResult],
    degraded_count: int,
) -> str:
    if task.last_error_code == "strict_contract_gap":
        return "audit_only"
    if degraded_count:
        return "degraded"
    if results and all(result.status in {"succeeded", "skipped"} for result in results):
        return "strict"
    return task.status


def parse_task_payload(
    task: MarketDataCollectionTask,
    results: Sequence[MarketDataCollectionTaskResult],
    snapshots: Mapping[str, MarketDataSnapshot],
) -> dict[str, object]:
    result = results[-1] if results else None
    metrics = parse_record(result.metrics_json) if result is not None else {}
    snapshot = (
        snapshots.get(result.snapshot_id)
        if result is not None and result.snapshot_id
        else None
    )
    degraded_count = sum(row.status == "degraded" for row in results)
    return {
        "id": task.id,
        "symbol": task.symbol,
        "market": task.market,
        "dimension_id": task.dimension,
        "start_date": task.start_date.isoformat(),
        "end_date": task.end_date.isoformat(),
        "status": task.status,
        "attempt_count": task.attempt_count,
        "max_attempts": task.max_attempts,
        "retryable": task.retryable,
        "next_retry_at": timestamp_iso(task.next_retry_at),
        "error_code": task.last_error_code,
        "error_message": task.last_error_message,
        **parse_task_failure(task, result, snapshot, metrics),
        **parse_result_metadata(result, metrics),
        "resolution_status": resolution_status(task, results, degraded_count),
        "degraded_count": degraded_count,
        "snapshot_id": next(
            (row.snapshot_id for row in reversed(results) if row.snapshot_id), None
        ),
    }


def summarize_results(
    results: Sequence[MarketDataCollectionTaskResult],
) -> dict[str, object]:
    counts = Counter(row.status for row in results)
    return {
        "total": len(results),
        "strict": counts["succeeded"],
        "degraded": counts["degraded"],
        "skipped": counts["skipped"],
        "failed": counts["failed"] + counts["data_gap"],
        "by_status": dict(counts),
    }


def parse_job_fields(job: MarketDataCollectionJob) -> dict[str, object]:
    checkpoint = parse_record(job.checkpoint_json)
    return {
        "id": job.id,
        "job_id": job.id,
        "job_type": job.job_type,
        "origin": job.origin,
        "subscription_id": job.subscription_id,
        "parent_job_id": job.parent_job_id,
        "mode": job.mode,
        "status": job.status,
        "symbols": parse_values(job.symbols_json),
        "dimensions": parse_values(job.dimensions_json),
        "start_date": job.start_date.isoformat(),
        "end_date": job.end_date.isoformat(),
        "max_concurrency": max(
            MIN_COLLECTION_CONCURRENCY,
            min(int(job.max_concurrency), MAX_COLLECTION_CONCURRENCY),
        ),
        "publish_when_complete": job.publish_when_complete,
        "progress": CollectionJobProgress.from_db(job.progress_json).public_payload(),
        "checkpoint": checkpoint,
        "agent_recovery": checkpoint.get("agent_recovery"),
        "research_archive": checkpoint.get("research_archive"),
        **(
            {
                "company_profile_dependencies": checkpoint["publication"][
                    "company_profile_dependencies"
                ]
            }
            if isinstance(checkpoint.get("publication"), Mapping)
            and isinstance(
                checkpoint["publication"].get("company_profile_dependencies"), Mapping
            )
            else {}
        ),
        **parse_publication_fields(job, checkpoint),
        "cancel_requested": job.cancel_requested,
        "error_summary": job.error_summary,
        "created_at": timestamp_iso(job.created_at),
        "started_at": timestamp_iso(job.started_at),
        "completed_at": timestamp_iso(job.completed_at),
    }


def collection_job_payload(
    session: Session, job: MarketDataCollectionJob, *, include_tasks: bool
) -> dict[str, object]:
    tasks = (
        list(
            session.scalars(
                select(MarketDataCollectionTask)
                .where(MarketDataCollectionTask.job_id == job.id)
                .order_by(
                    MarketDataCollectionTask.symbol, MarketDataCollectionTask.dimension
                )
            )
        )
        if include_tasks
        else []
    )
    grouped = load_daily_results(session, tasks)
    results = [result for group in grouped.values() for result in group]
    snapshots = load_result_snapshots(session, results)
    return {
        **parse_job_fields(job),
        "resolution_summary": summarize_results(results),
        "tasks": [
            parse_task_payload(task, grouped.get(task.id, ()), snapshots)
            for task in tasks
        ],
    }
