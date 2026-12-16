"""Collection request validation and ordered multi-session fund scheduling."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import date, timedelta
from typing import Any, NotRequired, Protocol, TypedDict

from sqlalchemy import select

from research_system.common.records import parse_values
from research_system.contracts.instruments import SecurityIdentity
from research_system.market_data.fund_collection_jobs import FUND_HOLDING_JOB_TYPE
from research_system.market_data.fund_holding_collection import (
    FundHoldingCollectionCoordinator,
)
from research_system.market_data.models import MarketDataCollectionJob
from research_system.market_data.service_inputs import (
    MarketDataServiceError,
    parse_market_date,
)
from research_system.market_data.service_interfaces import (
    deferred_fund_submit,
    fund_local_date,
)
from research_system.market_data.service_job_queries import job_contains_symbol
from research_system.market_data.trading_calendar import trading_dates
from research_system.persistence.database import StrategyDatabase

MAX_TRADING_DAYS_MISSING_OR_STALE = 20
MAX_TRADING_DAYS_FORCE_ALL = 5
MAX_CALENDAR_SPAN_DAYS = 45


class ResolveTarget(Protocol):
    def __call__(self, symbol: str, *, asset_family: str) -> SecurityIdentity: ...


@dataclass(frozen=True)
class CollectionTargets:
    identities: list[SecurityIdentity]
    is_fund: bool
    start_date: date
    end_date: date

    @classmethod
    def from_request(
        cls, request: Mapping[str, Any], resolve: ResolveTarget
    ) -> CollectionTargets:
        if bool(request.get("publish_when_complete", False)):
            raise MarketDataServiceError(
                "manual_auto_publish_not_allowed",
                "人工采集任务必须在采集完成后显式确认冻结",
                status_code=422,
            )
        asset_family = str(request.get("asset_family") or "auto").strip().lower()
        identities = [
            resolve(symbol, asset_family=asset_family) for symbol in request["symbols"]
        ]
        resolved_families = {
            "fund" if identity.is_fund else "equity" for identity in identities
        }
        if len(resolved_families) != 1:
            raise MarketDataServiceError(
                "mixed_asset_collection_unsupported",
                "一次采集任务不能混合基金与股票，请分别创建任务",
                status_code=422,
            )
        resolved_family = next(iter(resolved_families))
        if asset_family not in {"auto", resolved_family}:
            raise MarketDataServiceError(
                "asset_type_mismatch",
                f"请求声明为 {asset_family}，但标的解析为 {resolved_family}",
                status_code=422,
            )
        start_date = parse_market_date(request["start_date"])
        end_date = parse_market_date(request["end_date"])
        return cls(identities, resolved_family == "fund", start_date, end_date)

    def parse_fund_code(self, request: Mapping[str, Any]) -> str:
        if request.get("include_research_archive") is not None or request.get(
            "research_document_requests"
        ):
            raise MarketDataServiceError(
                "fund_research_archive_option_unsupported",
                "原文归档选项适用于股票任务；基金入口继续使用完整持仓采集工作流",
                status_code=422,
            )
        if len(self.identities) != 1:
            raise MarketDataServiceError(
                "fund_collection_single_parent_required",
                "每个基金持仓任务只能指定一只父基金",
                status_code=422,
            )
        if self.end_date < self.start_date:
            raise MarketDataServiceError(
                "collection_date_range_invalid",
                "结束日期不能早于开始日期",
                status_code=422,
            )
        if int(request.get("top_n") or 10) != 10:
            raise MarketDataServiceError(
                "fund_top_n_must_be_ten",
                "基金入口固定分析前十大持仓",
                status_code=422,
            )
        requested_dimensions = request.get("dimensions", "all")
        if requested_dimensions != "all" and parse_values(requested_dimensions) != [
            "fund_top_holdings"
        ]:
            raise MarketDataServiceError(
                "fund_equity_contract_partial",
                "基金十大持仓分析固定采集每只股票的完整 22 槽合同",
                status_code=422,
            )
        return self.identities[0].code


class _FundJobArgs(TypedDict):
    tenant_id: str
    user_id: str
    actor_id: str
    fund_code: str
    as_of_date: date
    equity_dimensions: str
    mode: str
    max_concurrency: int
    publish_when_complete: bool
    submit: NotRequired[bool]


@dataclass(frozen=True)
class FundCollectionRequest:
    tenant_id: str
    user_id: str
    actor_id: str
    fund_code: str
    start_date: date
    end_date: date
    mode: str
    max_concurrency: int

    def job_args(self, day: date) -> _FundJobArgs:
        return {
            "tenant_id": self.tenant_id,
            "user_id": self.user_id,
            "actor_id": self.actor_id,
            "fund_code": self.fund_code,
            "as_of_date": day,
            "equity_dimensions": "all",
            "mode": self.mode,
            "max_concurrency": self.max_concurrency,
            "publish_when_complete": False,
        }

    def _trading_days(
        self, coordinator: FundHoldingCollectionCoordinator
    ) -> tuple[list[date], list[str]]:
        mode, start_date, end_date = self.mode, self.start_date, self.end_date
        if mode not in {"missing_or_stale", "force_all"}:
            raise MarketDataServiceError(
                "collection_mode_invalid",
                "不支持的采集模式",
                status_code=422,
            )
        current_shanghai_date = fund_local_date(coordinator)
        if end_date > current_shanghai_date:
            raise MarketDataServiceError(
                "collection_future_date",
                "基金持仓采集不能请求上海市场尚未发生的未来日期",
                status_code=422,
            )
        if (end_date - start_date).days + 1 > MAX_CALENDAR_SPAN_DAYS:
            raise MarketDataServiceError(
                "fund_collection_range_too_large",
                f"基金多日区间跨度不能超过 {MAX_CALENDAR_SPAN_DAYS} 个自然日",
                status_code=422,
            )
        target_dates = sorted(trading_dates(start_date, end_date))
        target_set = set(target_dates)
        all_calendar_days = [
            start_date + timedelta(days=offset)
            for offset in range((end_date - start_date).days + 1)
        ]
        skipped_non_trading_days = [
            day.isoformat() for day in all_calendar_days if day not in target_set
        ]
        if not target_dates:
            raise MarketDataServiceError(
                "fund_collection_no_trading_days",
                "所选日期区间内没有 A 股交易日，请调整起止日期",
                status_code=422,
            )
        max_trading_days = (
            MAX_TRADING_DAYS_FORCE_ALL
            if mode == "force_all"
            else MAX_TRADING_DAYS_MISSING_OR_STALE
        )
        if len(target_dates) > max_trading_days:
            raise MarketDataServiceError(
                "fund_collection_range_too_large",
                f"基金多日采集在 {mode} 模式下单次最多支持 {max_trading_days} 个交易日（当前包含 {len(target_dates)} 个交易日）",
                status_code=422,
            )
        return target_dates, skipped_non_trading_days

    def _active_jobs(
        self, database: StrategyDatabase, target_dates: Sequence[date]
    ) -> dict[date, str]:
        normalized_symbol = str(self.fund_code).strip().upper()
        active_by_date: dict[date, str] = {}
        with database.session() as session:
            active_rows = list(
                session.scalars(
                    select(MarketDataCollectionJob)
                    .where(
                        MarketDataCollectionJob.tenant_id == self.tenant_id,
                        MarketDataCollectionJob.user_id == self.user_id,
                        MarketDataCollectionJob.job_type == FUND_HOLDING_JOB_TYPE,
                        MarketDataCollectionJob.parent_job_id.is_(None),
                        MarketDataCollectionJob.start_date.in_(target_dates),
                        MarketDataCollectionJob.end_date
                        == MarketDataCollectionJob.start_date,
                        MarketDataCollectionJob.status.in_(("queued", "running")),
                        MarketDataCollectionJob.cancel_requested.is_(False),
                    )
                    .order_by(MarketDataCollectionJob.created_at.desc())
                )
            )
            for row in active_rows:
                if job_contains_symbol(row, normalized_symbol):
                    active_by_date.setdefault(row.start_date, row.id)
        return active_by_date

    def schedule(
        self, database: StrategyDatabase, coordinator: FundHoldingCollectionCoordinator
    ) -> dict[str, object]:
        target_dates, skipped = self._trading_days(coordinator)
        active = self._active_jobs(database, target_dates)
        submit = deferred_fund_submit(coordinator)
        ordered: list[Mapping[str, Any]] = []
        created: list[Mapping[str, Any]] = []
        reused: list[Mapping[str, Any]] = []
        pending: list[str] = []
        for day in target_dates:
            existing = active.get(day)
            if existing is not None:
                job = coordinator.get_job(
                    existing, tenant_id=self.tenant_id, user_id=self.user_id
                )
                reused.append(job)
            else:
                args = self.job_args(day)
                if submit is not None:
                    args["submit"] = False
                job = coordinator.create_job(**args)
                created.append(job)
                if submit is not None:
                    job_id = _parse_submission_id(job)
                    if job_id:
                        pending.append(job_id)
            ordered.append(job)

        # Defer the entire batch until all days have been created successfully.
        if submit is not None:
            for job_id in pending:
                submit(job_id)
        primary: dict[str, object] = dict(ordered[0])
        primary["created_jobs"] = created
        primary["reused_jobs"] = reused
        primary["skipped_non_trading_days"] = skipped
        primary["requested_range"] = {
            "start_date": self.start_date.isoformat(),
            "end_date": self.end_date.isoformat(),
        }
        primary["trading_dates"] = [day.isoformat() for day in target_dates]
        return primary


def _parse_submission_id(job: Mapping[str, Any]) -> str:
    # External launchers can return either of the two legacy identifier fields.
    return str(job.get("job_id") or job.get("id") or "").strip()
