"""Validate a single fund and enqueue one holdings task with the caller's clock."""

from __future__ import annotations

import re
from collections.abc import Callable, Iterable, Mapping
from datetime import date, datetime
from typing import TYPE_CHECKING, Any, NotRequired, TypedDict, cast

from sqlalchemy import CursorResult, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from research_system.common.records import parse_record, parse_values
from research_system.contracts.collection_jobs import CollectionJobRequest
from research_system.market_data.collection_jobs import (
    EQUITY_COLLECTION_JOB_TYPES,
    CollectionJobError,
    CollectionLaunch,
    claim_authorized_subscription,
    insert_queued_job,
    parse_concurrency,
    parse_subscription_claim,
)
from research_system.market_data.collection_store import CollectionStore
from research_system.market_data.contracts import CollectionStatus, canonical_hash
from research_system.market_data.dimension_contracts import DimensionRegistry
from research_system.market_data.models import (
    MarketDataCollectionJob,
    MarketDataCollectionTask,
)
from research_system.runtime.core.id_utils import generate_ulid

if TYPE_CHECKING:
    from research_system.market_data.collection import MarketDataCollectionCoordinator

FUND_HOLDING_JOB_TYPE = "fund_holding_expansion"
FUND_MARKET = "CN_FUND"
FUND_EXCHANGE_TIMEZONE = "Asia/Shanghai"
_FUND_CODE = re.compile(r"^(?:OF)?(?P<code>\d{6})(?:\.(?:OF|FUND))?$", re.IGNORECASE)


class FundExpansionFailure(RuntimeError):
    def __init__(
        self,
        code: str,
        message: str,
        *,
        provider_status: str,
        retryable: bool,
        snapshot_id: str | None = None,
    ) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.provider_status = provider_status
        self.retryable = retryable
        self.snapshot_id = snapshot_id


class FundClaim(TypedDict):
    job_id: str
    task_id: str
    lease_owner: str
    lease_until: datetime
    tenant_id: str
    user_id: str
    actor_id: str
    origin: str
    subscription_id: str | None
    fund_code: str
    as_of_date: date
    mode: str
    max_concurrency: int
    publish_when_complete: bool
    investment_cycle: str
    equity_dimensions: list[str]
    retry_scope_by_symbol: dict[str, list[str]]
    attempt: int
    checkpoint: Mapping[str, Any]


class FundChildRun(TypedDict):
    job_id: str
    symbols: list[str]
    dimensions: list[str]
    status: str
    attempt: int
    wait_for_existing: NotRequired[bool]


def parse_fund_retry_scope(checkpoint: Mapping[str, Any]) -> dict[str, list[str]]:
    return {
        str(symbol): [str(dimension) for dimension in dimensions]
        for symbol, dimensions in parse_record(checkpoint.get("retry_scope_by_symbol")).items()
    }


def fund_dimension(registry: DimensionRegistry) -> str:
    if len(registry.dimension_ids) != 1:
        raise ValueError("fund holding coordinator requires a one-slot registry")
    dimension = registry.dimension_ids[0]
    if dimension != "fund_top_holdings":
        raise ValueError("fund holding registry must expose fund_top_holdings")
    return dimension


def parse_equity_dimensions(registry: DimensionRegistry, values: Iterable[str] | str) -> list[str]:
    registry_ids = list(registry.dimension_ids)
    if isinstance(values, str):
        if values.strip().lower() == "all":
            return registry_ids
        values = [values]
    normalized = list(dict.fromkeys(str(item or "").strip() for item in values))
    unknown = [item for item in normalized if item not in registry_ids]
    if unknown:
        raise CollectionJobError(
            "collection_dimensions_invalid",
            f"未知股票采集维度：{', '.join(unknown)}",
        )
    if not normalized:
        raise CollectionJobError(
            "collection_dimensions_invalid",
            "基金持仓扩展至少需要一个股票采集维度",
        )
    if normalized != registry_ids:
        raise CollectionJobError(
            "fund_equity_contract_partial",
            "基金持仓扩展必须覆盖完整股票数据合同，不能选择部分维度",
        )
    return normalized


def parse_fund_code(value: str) -> str:
    match = _FUND_CODE.fullmatch(str(value or "").strip())
    if match is None:
        raise CollectionJobError(
            "fund_code_invalid",
            "基金代码必须是六位代码",
        )
    return match.group("code")


def parse_fund_symbol(
    *,
    fund_code: str | None,
    symbols: Iterable[str] | None,
) -> str:
    symbol_rows: list[str] = []
    if symbols is not None:
        symbol_rows = (
            [symbols]
            if isinstance(symbols, str)
            else [str(item) for item in symbols]
        )
        if len(symbol_rows) != 1:
            raise CollectionJobError(
                "fund_collection_symbol_count_invalid",
                "基金持仓父任务必须且只能包含一个基金代码",
            )
    candidates = [
        parse_fund_code(value)
        for value in [fund_code, *symbol_rows]
        if value is not None and str(value).strip()
    ]
    if not candidates:
        raise CollectionJobError("fund_code_missing", "基金持仓采集需要 fund_code")
    if len(set(candidates)) != 1:
        raise CollectionJobError(
            "fund_collection_symbol_conflict",
            "fund_code 与 symbols 指向不同基金",
        )
    return candidates[0]


def parse_fund_day(
    *,
    as_of_date: date | None,
    start_date: date | None,
    end_date: date | None,
) -> date:
    if (start_date is None) != (end_date is None):
        raise CollectionJobError(
            "fund_collection_date_range_invalid",
            "订阅兼容调用必须同时提供 start_date 与 end_date",
        )
    if start_date is not None and start_date != end_date:
        raise CollectionJobError(
            "fund_collection_date_range_invalid",
            "基金持仓父任务仅支持单日采集",
        )
    candidates = [value for value in (as_of_date, start_date) if value is not None]
    if not candidates:
        raise CollectionJobError(
            "fund_collection_date_missing",
            "基金持仓采集需要 as_of_date 或单日 start_date/end_date",
        )
    if len(set(candidates)) != 1:
        raise CollectionJobError(
            "fund_collection_date_conflict",
            "as_of_date 与 start_date/end_date 不一致",
        )
    return candidates[0]


def parse_parent_dimension(values: Iterable[str] | str, registry: DimensionRegistry) -> str:
    normalized = (
        [values]
        if isinstance(values, str)
        else [str(item or "").strip() for item in values]
    )
    dimension = fund_dimension(registry)
    if normalized != [dimension]:
        raise CollectionJobError(
            "fund_collection_dimensions_invalid",
            "基金持仓父任务只允许 fund_top_holdings 单槽",
        )
    return dimension


def parse_fund_launch(
    *, tenant_id: str, user_id: str, actor_id: str,
    registry: DimensionRegistry, equity_collection: MarketDataCollectionCoordinator,
    local_today: Callable[[], date], fund_code: str | None, symbols: Iterable[str] | None,
    as_of_date: date | None, start_date: date | None, end_date: date | None,
    dimensions: Iterable[str] | str | None, equity_dimensions: Iterable[str] | str,
    mode: str, max_concurrency: int, publish_when_complete: bool, idempotency_key: str | None,
    investment_cycle: str, origin: str, subscription_id: str | None, subscription_claim_until: datetime | None,
) -> CollectionLaunch:
    code = parse_fund_symbol(fund_code=fund_code, symbols=symbols)
    day = parse_fund_day(as_of_date=as_of_date, start_date=start_date, end_date=end_date)
    dimension = parse_parent_dimension(dimensions, registry) if dimensions is not None else None
    if day > local_today():
        raise CollectionJobError("collection_future_date", "基金持仓采集不能请求上海市场尚未发生的未来日期")
    if mode not in {"missing_or_stale", "force_all"}:
        raise CollectionJobError("collection_mode_invalid", "不支持的采集模式")
    origin, claim_until = parse_subscription_claim(origin, subscription_id, subscription_claim_until)
    subscription_id = str(subscription_id or "").strip() or None
    if investment_cycle not in {"short_term", "mid_term", "long_term"}:
        raise CollectionJobError(
            "fund_investment_cycle_invalid",
            "investment_cycle 必须是 short_term、mid_term 或 long_term",
        )
    stocks = parse_equity_dimensions(equity_collection.registry, equity_dimensions)
    concurrency = parse_concurrency(max_concurrency)
    if dimension is None:
        dimension = fund_dimension(registry)
    request = CollectionJobRequest(
        fund_code=code, symbols=[code], as_of_date=day.isoformat(),
        start_date=day.isoformat(), end_date=day.isoformat(), dimensions=[dimension],
        equity_dimensions=stocks, mode=mode, max_concurrency=concurrency,
        publish_when_complete=bool(publish_when_complete), origin=origin,
        subscription_id=subscription_id, asset_family="fund", top_n=10,
        investment_cycle=investment_cycle,
    )
    return CollectionLaunch(
        tenant_id=tenant_id, user_id=user_id, actor_id=actor_id,
        idempotency_key=str(idempotency_key or generate_ulid()), job_type=FUND_HOLDING_JOB_TYPE,
        start_date=day, end_date=day, subscription_id=subscription_id,
        claim_until=claim_until, request=request,
    )


def existing_parent_id(store: CollectionStore, session: Session, launch: CollectionLaunch) -> str | None:
    existing = store.find_idempotent_job(
        session, tenant_id=launch.tenant_id, user_id=launch.user_id, idempotency_key=launch.idempotency_key,
    )
    if existing is None:
        return None
    request = launch.request
    if existing.job_type != FUND_HOLDING_JOB_TYPE:
        raise CollectionJobError(
            "collection_idempotency_conflict",
            "idempotency_key 已被其他类型采集任务使用",
            status_code=409,
        )
    stored = CollectionJobRequest.from_db(existing.request_json)
    if canonical_hash(stored.public_payload()) != canonical_hash(request.public_payload()):
        raise CollectionJobError(
            "collection_idempotency_conflict",
            "idempotency_key 已绑定其他基金采集请求",
            status_code=409,
        )
    return existing.id


def create_or_replay_fund(
    store: CollectionStore, launch: CollectionLaunch, collection_time: Callable[[], datetime],
) -> tuple[str, bool]:
    # Fund subscription claims and inserts share the transaction of the initial lookup.
    try:
        with store.database.session() as session:
            existing = existing_parent_id(store, session, launch)
            if existing is not None:
                job_id, created = existing, False
            else:
                if launch.request.origin == "subscription" and launch.claim_until is not None:
                    claim_authorized_subscription(session, launch, collection_time())
                job = insert_queued_job(session, launch)
                session.add(MarketDataCollectionTask(
                    job_id=job.id, symbol=launch.request.symbols[0], market=FUND_MARKET,
                    exchange_timezone=FUND_EXCHANGE_TIMEZONE, dimension=launch.request.dimensions[0],
                    start_date=launch.start_date, end_date=launch.end_date,
                    status=CollectionStatus.QUEUED.value,
                ))
                job_id, created = job.id, True
    except (CollectionJobError, IntegrityError) as exc:
        match exc:
            case CollectionJobError(code=code) if code != "collection_subscription_claim_lost":
                raise
        # A concurrent winner is visible only after the failed transaction has closed.
        with store.database.session() as session:
            winner = existing_parent_id(store, session, launch)
            if winner is None:
                raise
            return winner, False
    else:
        return job_id, created


def lock_fund_job(session: Session, job_id: str) -> MarketDataCollectionJob | None:
    """Take a write lock that also serializes correctly on SQLite."""

    locked = session.execute(
        update(MarketDataCollectionJob)
        .where(
            MarketDataCollectionJob.id == job_id,
            MarketDataCollectionJob.job_type == FUND_HOLDING_JOB_TYPE,
        )
        .values(updated_at=MarketDataCollectionJob.updated_at)
    )
    if cast(CursorResult[tuple[()]], locked).rowcount != 1:
        return None
    job = session.get(MarketDataCollectionJob, job_id)
    if job is not None:
        session.refresh(job)
    return job


def owned_parent_job(
    session: Session,
    job_id: str,
    *,
    tenant_id: str,
    user_id: str,
    lock: bool = False,
) -> MarketDataCollectionJob:
    job = (
        lock_fund_job(session, job_id)
        if lock
        else session.get(MarketDataCollectionJob, job_id)
    )
    if (
        job is None
        or job.job_type != FUND_HOLDING_JOB_TYPE
        or job.tenant_id != tenant_id
        or job.user_id != user_id
    ):
        raise CollectionJobError(
            "collection_job_not_found",
            "未找到基金持仓扩展任务",
            status_code=404,
        )
    return job


def parent_task(session: Session, job_id: str) -> MarketDataCollectionTask:
    tasks = list(
        session.scalars(
            select(MarketDataCollectionTask).where(
                MarketDataCollectionTask.job_id == job_id
            )
        )
    )
    if len(tasks) != 1:
        raise RuntimeError(
            "fund holding expansion requires exactly one parent task"
        )
    return tasks[0]


def cancel_linked_active_children(
    session: Session,
    *,
    parent_job_id: str,
    now: datetime,
    reason: str,
) -> None:
    children = list(
        session.scalars(
            select(MarketDataCollectionJob).where(
                MarketDataCollectionJob.parent_job_id == parent_job_id,
                MarketDataCollectionJob.job_type.in_(EQUITY_COLLECTION_JOB_TYPES),
                MarketDataCollectionJob.status.in_(
                    (CollectionStatus.QUEUED.value, CollectionStatus.RUNNING.value)
                ),
            )
        )
    )
    for child in children:
        child.status = CollectionStatus.CANCELLED.value
        child.cancel_requested = True
        child.lease_owner = None
        child.lease_until = None
        child.error_summary = reason
        child.updated_at = now
        child.completed_at = now
        session.query(MarketDataCollectionTask).filter(
            MarketDataCollectionTask.job_id == child.id,
            MarketDataCollectionTask.status.in_(
                (CollectionStatus.QUEUED.value, CollectionStatus.RUNNING.value)
            ),
        ).update(
            {
                "status": CollectionStatus.CANCELLED.value,
                "retryable": False,
                "next_retry_at": None,
                "lease_owner": None,
                "lease_until": None,
                "updated_at": now,
                "completed_at": now,
            },
            synchronize_session=False,
        )


def parse_job_scope(job: MarketDataCollectionJob) -> tuple[list[str], list[str]]:
    return parse_values(job.symbols_json), parse_values(job.dimensions_json)


def parse_fund_checkpoint(job: MarketDataCollectionJob) -> dict[str, object]:
    return parse_record(job.checkpoint_json)


def parse_agent_recovery(checkpoint: Mapping[str, Any]) -> dict[str, object]:
    return parse_record(checkpoint.get("agent_recovery"))


def parse_recovery_children(checkpoint: Mapping[str, Any]) -> list[str]:
    return [
        str(child_id)
        for child_id in parse_values(checkpoint.get("child_job_ids"))
        if str(child_id).strip()
    ]


def parse_publication_status(checkpoint: Mapping[str, Any]) -> object:
    return parse_record(checkpoint.get("publication")).get("status")
