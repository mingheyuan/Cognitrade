"""Validate equity collection launches and persist the job with its task scope."""

from __future__ import annotations

from collections.abc import Callable, Iterable
from dataclasses import dataclass
from datetime import UTC, date, datetime
from typing import Any, cast

from sqlalchemy import CursorResult, update
from sqlalchemy.orm import Session

from research_system.contracts.collection_jobs import (
    CollectionJobProgress,
    CollectionJobRequest,
)
from research_system.market_data.collection_queries import (
    MAX_COLLECTION_CONCURRENCY,
    MIN_COLLECTION_CONCURRENCY,
)
from research_system.market_data.contracts import CollectionStatus, canonical_hash
from research_system.market_data.dimension_contracts import DimensionRegistry
from research_system.market_data.models import (
    MarketDataCollectionJob,
    MarketDataCollectionTask,
    MarketDataSubscription,
)
from research_system.runtime.core.id_utils import generate_ulid

EQUITY_COLLECTION_JOB_TYPES = frozenset({"current_refresh", "historical_backfill"})


class CollectionJobError(RuntimeError):
    def __init__(self, code: str, message: str, *, status_code: int = 400,
                 details: dict[str, Any] | None = None) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.status_code = status_code
        self.details = dict(details) if details is not None else {}


def market_scope(symbol: str) -> tuple[str, str]:
    upper = str(symbol or "").strip().upper()
    if upper.endswith(".HK") or upper.startswith("HK"):
        return "HK_EQUITY", "Asia/Hong_Kong"
    if upper.endswith((".US", ".NYSE", ".NASDAQ")):
        return "US_EQUITY", "America/New_York"
    return "CN_EQUITY", "Asia/Shanghai"


def parse_symbols(values: Iterable[str]) -> list[str]:
    return list(
        dict.fromkeys(
            str(item or "").strip().upper()
            for item in values
            if str(item or "").strip()
        )
    )


def parse_dimensions(registry: DimensionRegistry, values: Iterable[str] | str) -> list[str]:
    if isinstance(values, str):
        if values.strip().lower() == "all":
            return list(registry.dimension_ids)
        values = [values]
    normalized = list(dict.fromkeys(str(item or "").strip() for item in values))
    unknown = [
        item for item in normalized if item not in registry.dimension_ids
    ]
    if unknown:
        raise CollectionJobError(
            "collection_dimensions_invalid",
            f"未知采集维度：{', '.join(unknown)}",
        )
    return normalized


def validate_collection_range(
    symbols: list[str], start_date: date, end_date: date, mode: str, local_today: Callable[[str], date],
) -> None:
    if not symbols:
        raise CollectionJobError(
            "collection_symbols_missing", "采集任务至少需要一个标的"
        )
    if end_date < start_date:
        raise CollectionJobError(
            "collection_date_range_invalid", "结束日期不能早于开始日期"
        )
    future_symbols = [
        symbol
        for symbol in symbols
        if end_date > local_today(market_scope(symbol)[1])
    ]
    if future_symbols:
        raise CollectionJobError(
            "collection_future_date",
            "采集任务不能请求标的交易所尚未发生的未来日期："
            + ", ".join(future_symbols),
        )
    if (end_date - start_date).days > 3650:
        raise CollectionJobError(
            "collection_range_too_large", "单个历史回补任务最多十年"
        )
    if mode not in {"missing_or_stale", "force_all"}:
        raise CollectionJobError("collection_mode_invalid", "不支持的采集模式")


def parse_subscription_claim(
    origin: str, subscription_id: str | None, subscription_claim_until: datetime | None,
) -> tuple[str, datetime | None]:
    normalized_origin = str(origin or "manual").strip().lower()
    if normalized_origin not in {"manual", "subscription"}:
        raise CollectionJobError(
            "collection_origin_invalid", "不支持的采集任务来源"
        )
    if (
        normalized_origin == "subscription"
        and not str(subscription_id or "").strip()
    ):
        raise CollectionJobError(
            "collection_subscription_missing",
            "订阅采集任务必须绑定 subscription_id",
        )
    if normalized_origin == "manual" and subscription_id is not None:
        raise CollectionJobError(
            "collection_subscription_invalid",
            "人工采集任务不能绑定 subscription_id",
        )
    if normalized_origin == "manual" and subscription_claim_until is not None:
        raise CollectionJobError(
            "collection_subscription_claim_invalid",
            "人工采集任务不能绑定订阅认领窗口",
        )
    normalized_claim_until = None
    if subscription_claim_until is not None:
        if subscription_claim_until.tzinfo is None:
            raise CollectionJobError(
                "collection_subscription_claim_invalid",
                "订阅认领时间必须包含时区",
            )
        normalized_claim_until = subscription_claim_until.astimezone(UTC)
    return normalized_origin, normalized_claim_until


def parse_archive_scope(
    request: CollectionJobRequest,
    registry: DimensionRegistry,
    archive_enabled: bool,
    include_research_archive: bool | None,
    research_document_requests: list[dict[str, str]] | None,
) -> None:
    if research_document_requests:
        from research_system.market_data.research_requests import (
            ResearchDocumentRequest,
        )
        try:
            if (len(research_document_requests) > 12 or len(request.symbols) != 1
                    or request.start_date != request.end_date or request.origin != "manual"
                    or include_research_archive is not True or not archive_enabled):
                raise ValueError("explicit single-stock/day archive scope required")
            leads = [ResearchDocumentRequest.model_validate(row) for row in research_document_requests]
            if any(row.dimension not in request.dimensions for row in leads):
                raise ValueError("source dimension outside collection scope")
        except (ValueError, TypeError):
            raise CollectionJobError("research_document_scope_invalid",
                "定向补证需要单股单日、明确启用原文归档，且 URL 和维度必须属于支持范围", status_code=422) from None
        request.research_document_requests = [
            {"dimension": dimension, "url": url}
            for dimension, url in dict.fromkeys((row.dimension, row.url) for row in leads)
        ]
    if archive_enabled and (
        include_research_archive is True or (
            include_research_archive is None and request.origin == "manual"
            and set(request.dimensions) == set(registry.dimension_ids)
        )
    ):
        request.include_research_archive = True


@dataclass(frozen=True, slots=True)
class CollectionLaunch:
    tenant_id: str
    user_id: str
    actor_id: str
    idempotency_key: str
    start_date: date
    end_date: date
    job_type: str
    subscription_id: str | None
    claim_until: datetime | None
    request: CollectionJobRequest


def parse_concurrency(max_concurrency: int) -> int:
    concurrency = int(max_concurrency)
    if not MIN_COLLECTION_CONCURRENCY <= concurrency <= MAX_COLLECTION_CONCURRENCY:
        raise CollectionJobError(
            "collection_concurrency_invalid",
            "采集并发必须在 1 到 5 之间",
            status_code=422,
        )
    return concurrency


def parse_collection_launch(
    *,
    registry: DimensionRegistry,
    local_today: Callable[[str], date],
    archive_enabled: bool,
    tenant_id: str,
    user_id: str,
    actor_id: str,
    symbols: Iterable[str],
    start_date: date,
    end_date: date,
    dimensions: Iterable[str] | str,
    mode: str,
    max_concurrency: int,
    publish_when_complete: bool,
    idempotency_key: str | None,
    origin: str,
    subscription_id: str | None,
    subscription_claim_until: datetime | None,
    parent_job_id: str | None,
    include_research_archive: bool | None,
    research_document_requests: list[dict[str, str]] | None,
) -> CollectionLaunch:
    symbols = parse_symbols(symbols)
    dimensions = parse_dimensions(registry, dimensions)
    validate_collection_range(symbols, start_date, end_date, mode, local_today)
    origin, claim_until = parse_subscription_claim(origin, subscription_id, subscription_claim_until)
    concurrency = parse_concurrency(max_concurrency)
    request = CollectionJobRequest(
        symbols=symbols,
        start_date=start_date.isoformat(),
        end_date=end_date.isoformat(),
        dimensions=dimensions,
        mode=mode,
        max_concurrency=concurrency,
        publish_when_complete=bool(publish_when_complete),
        origin=origin,
        subscription_id=str(subscription_id or "").strip() or None,
        parent_job_id=str(parent_job_id or "").strip() or None,
    )
    parse_archive_scope(request, registry, archive_enabled, include_research_archive, research_document_requests)
    expected_job_type = (
        "current_refresh"
        if start_date == end_date
        and all(
            end_date == local_today(market_scope(symbol)[1])
            for symbol in symbols
        )
        else "historical_backfill"
    )
    return CollectionLaunch(
        tenant_id=tenant_id,
        user_id=user_id,
        actor_id=actor_id,
        idempotency_key=str(idempotency_key or generate_ulid()),
        start_date=start_date,
        end_date=end_date,
        job_type=expected_job_type,
        subscription_id=subscription_id,
        claim_until=claim_until,
        request=request,
    )


def validate_idempotent_job(
    job: MarketDataCollectionJob,
    *,
    request: CollectionJobRequest,
) -> None:
    if job.job_type not in EQUITY_COLLECTION_JOB_TYPES:
        raise CollectionJobError(
            "collection_idempotency_conflict",
            "idempotency_key 已被其他类型采集任务使用",
            status_code=409,
        )
    stored = CollectionJobRequest.from_db(job.request_json)
    if canonical_hash(stored.equity_identity()) != canonical_hash(request.equity_identity()):
        raise CollectionJobError(
            "collection_idempotency_conflict",
            "idempotency_key 已绑定其他股票采集请求",
            status_code=409,
        )


def validate_collection_parent(session: Session, launch: CollectionLaunch) -> None:
    if launch.request.parent_job_id is None:
        return
    parent = session.get(MarketDataCollectionJob, launch.request.parent_job_id)
    if parent is None or parent.tenant_id != launch.tenant_id or parent.user_id != launch.user_id:
        raise CollectionJobError(
            "collection_parent_job_not_found",
            "未找到同一主体下的父采集任务",
            status_code=404,
        )


def claim_subscription(session: Session, launch: CollectionLaunch) -> None:
    if launch.request.origin != "subscription" or launch.claim_until is None:
        return
    claim_authorized_subscription(session, launch, datetime.now(UTC))


def claim_authorized_subscription(session: Session, launch: CollectionLaunch, now: datetime) -> None:
    # The scheduler owns the exact subscription key and UTC claim window.
    result = session.execute(
        update(MarketDataSubscription)
        .where(
            MarketDataSubscription.id == str(launch.subscription_id),
            MarketDataSubscription.tenant_id == launch.tenant_id,
            MarketDataSubscription.user_id == launch.user_id,
            MarketDataSubscription.enabled.is_(True),
            MarketDataSubscription.next_run_at == launch.claim_until,
            MarketDataSubscription.last_status == "authorized",
        )
        .values(last_status="launching", updated_at=now)
    )
    if cast(CursorResult[tuple[()]], result).rowcount != 1:
        raise CollectionJobError(
            "collection_subscription_claim_lost",
            "订阅在任务创建前已关闭、改期或被其他调度器接管",
            status_code=409,
        )


def insert_queued_job(session: Session, launch: CollectionLaunch) -> MarketDataCollectionJob:
    request = launch.request
    job = MarketDataCollectionJob(
        tenant_id=launch.tenant_id,
        user_id=launch.user_id,
        idempotency_key=launch.idempotency_key,
        origin=request.origin,
        subscription_id=request.subscription_id,
        parent_job_id=request.parent_job_id,
        job_type=launch.job_type,
        mode=request.mode,
        status=CollectionStatus.QUEUED.value,
        symbols_json=request.symbols,
        dimensions_json=request.dimensions,
        start_date=launch.start_date,
        end_date=launch.end_date,
        max_concurrency=request.max_concurrency,
        publish_when_complete=request.publish_when_complete,
        request_json=request.to_db(),
        progress_json=CollectionJobProgress(completed=0, total=len(request.symbols) * len(request.dimensions)).to_db(),
        checkpoint_json={},
        requested_by=launch.actor_id,
    )
    session.add(job)
    session.flush()
    return job


def insert_collection_job(session: Session, launch: CollectionLaunch) -> str:
    request = launch.request
    job = insert_queued_job(session, launch)
    for symbol in request.symbols:
        market, exchange_timezone = market_scope(symbol)
        for dimension in request.dimensions:
            session.add(
                MarketDataCollectionTask(
                    job_id=job.id,
                    symbol=symbol,
                    market=market,
                    exchange_timezone=exchange_timezone,
                    dimension=dimension,
                    start_date=launch.start_date,
                    end_date=launch.end_date,
                    status=CollectionStatus.QUEUED.value,
                )
            )
    return job.id
