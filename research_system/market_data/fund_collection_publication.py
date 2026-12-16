"""Build and confirm one atomic freeze for a fund and its ten portfolio holdings."""

from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import date, datetime
from threading import RLock
from typing import TYPE_CHECKING, Any, TypedDict, cast
from zoneinfo import ZoneInfo

from sqlalchemy.orm import Session

from research_system.common.records import parse_record, parse_values
from research_system.common.timeutil import timestamp_iso
from research_system.market_data.bundles import (
    BundleIntegrityError,
    BundlePublisher,
    IncompleteBundleError,
)
from research_system.market_data.collection_jobs import CollectionJobError, market_scope
from research_system.market_data.collection_publication import (
    BundleProposal,
    FreezeDecision,
    FreezeWindow,
    parse_freeze_time,
    verify_candidate,
)
from research_system.market_data.contracts import (
    CollectionStatus,
    SnapshotStatus,
    canonical_hash,
)
from research_system.market_data.dimension_contracts import DimensionRegistry
from research_system.market_data.fund_collection_jobs import (
    FUND_EXCHANGE_TIMEZONE,
    FUND_MARKET,
    lock_fund_job,
    parent_task,
    parse_agent_recovery,
    parse_fund_checkpoint,
    parse_publication_status,
)
from research_system.market_data.models import (
    MarketDataCollectionJob,
    MarketDataCollectionTask,
)
from research_system.market_data.repository import MarketDataRepository
from research_system.persistence.database import StrategyDatabase

if TYPE_CHECKING:
    from research_system.market_data.collection import MarketDataCollectionCoordinator


class PortfolioProposal(BundleProposal):
    asset_role: str
    contract_version: str
    quality: str
    items: list[Mapping[str, object]]
    degraded_dimensions: list[Mapping[str, object]]


class PortfolioPayload(TypedDict):
    version: str
    job_id: str
    evaluated_at: str
    bundles: list[PortfolioProposal]


class PortfolioCandidate(FreezeDecision, PortfolioPayload):
    bundle_count: int
    missing_dimensions: list[str]
    gap_reasons: list[str]
    quality: str


def bundle_proposal_requires_degraded_ack(proposal: Mapping[str, Any]) -> bool:
    """Keep report readiness separate from strict data completeness.

    ``BundlePublisher.propose().degraded`` means the report gate itself did
    not pass.  A UZI-safe historical Bundle can still pass that gate while
    carrying disclosed data gaps and ``quality=degraded``.  The parent fund
    freeze must surface those gaps and require an explicit acknowledgement.
    """

    return (
        bool(proposal.get("degraded"))
        or str(proposal.get("quality") or "").strip().lower() == "degraded"
        or bool(proposal.get("missing_dimensions"))
    )


def parse_portfolio_symbols(checkpoint: Mapping[str, Any]) -> list[str]:
    holdings = parse_values(checkpoint.get("holdings"))
    symbols = [str(item.get("symbol") or "").strip().upper() for item in holdings]
    if len(holdings) != 10 or len(set(symbols)) != 10 or any(not item for item in symbols):
        raise CollectionJobError(
            "fund_top_holdings_contract_gap",
            "基金冻结候选必须精确包含十只不重复持仓股票",
            status_code=409,
        )
    return symbols


def parse_publication(checkpoint: Mapping[str, Any]) -> dict[str, object]:
    return parse_record(checkpoint.get("publication"))


def parse_parent_symbol(job: MarketDataCollectionJob) -> str:
    return str((job.symbols_json or [""])[0])


def propose_parent(
    publisher: BundlePublisher,
    job: MarketDataCollectionJob,
    window: FreezeWindow,
    expected_snapshot: object,
) -> PortfolioProposal:
    symbol = parse_parent_symbol(job)
    local_day = window.evaluated_at.astimezone(ZoneInfo(FUND_EXCHANGE_TIMEZONE)).date()
    proposal = publisher.propose(
        symbol=symbol,
        market=FUND_MARKET,
        as_of_date=job.start_date,
        cutoff_at=window.cutoff_for(symbol, job.start_date, local_day),
        exchange_timezone=FUND_EXCHANGE_TIMEZONE,
        now=window.evaluated_at,
    )
    proposal["asset_role"] = "fund"
    if len(proposal["items"]) != 1 or proposal["items"][0]["snapshot_id"] != str(
        expected_snapshot or ""
    ):
        raise CollectionJobError(
            "collection_freeze_proposal_changed",
            "基金持仓快照已变化，请刷新采集任务后重新确认",
            status_code=409,
        )
    return cast(PortfolioProposal, proposal)


def propose_holdings(
    publisher: BundlePublisher,
    symbols: list[str],
    as_of: date,
    window: FreezeWindow,
) -> tuple[list[PortfolioProposal], set[str]]:
    bundles: list[PortfolioProposal] = []
    gap_reasons: set[str] = set()
    for symbol in symbols:
        market, exchange_timezone = market_scope(symbol)
        local_day = window.evaluated_at.astimezone(ZoneInfo(exchange_timezone)).date()
        proposal = publisher.propose(
            symbol=symbol,
            market=market,
            as_of_date=as_of,
            cutoff_at=window.cutoff_for(symbol, as_of, local_day),
            exchange_timezone=exchange_timezone,
            now=window.evaluated_at,
            allow_degraded=as_of != local_day,
        )
        proposal["asset_role"] = "holding"
        # A retained price can pass the native report gate despite an
        # incomplete identity. Keep the actual snapshot and require consent.
        if any(
            item["dimension"] == "0_basic" and item["status"] == SnapshotStatus.DATA_GAP.value
            for item in proposal["items"]
        ):
            gap_reasons.add("degraded_0_basic")
            proposal["quality"] = "degraded"
            proposal["missing_dimensions"] = sorted({*proposal["missing_dimensions"], "0_basic"})
            proposal["degraded_dimensions"] = [
                gap for gap in proposal["degraded_dimensions"] if gap["dimension"] != "0_basic"
            ] + [{"dimension": "0_basic", "status": "data_gap", "reason": "degraded_0_basic"}]
        bundles.append(cast(PortfolioProposal, proposal))
    return bundles, gap_reasons


def parse_task_checkpoint(task: MarketDataCollectionTask) -> dict[str, object]:
    return parse_record(task.checkpoint_json)


def publication_lock_scopes(
    candidate: PortfolioPayload,
) -> list[tuple[str, str, str, date]]:
    """Return all candidate Bundle scopes in a process-independent order."""

    scopes = {
        (
            str(proposal["contract_version"]),
            str(proposal["symbol"]).strip().upper(),
            str(proposal["market"]).strip().upper(),
            date.fromisoformat(str(proposal["as_of_date"])),
        )
        for proposal in candidate["bundles"]
    }
    return sorted(scopes)


def publication_fields(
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
    if recovery.get("status") in {"queued", "running", "cancelling"}:
        return {
            "publication_status": "recovering",
            "freeze_status": "awaiting_recovery",
            "can_confirm_freeze": False,
            "publication_candidate": None,
        }
    if job.status not in {
        CollectionStatus.SUCCEEDED.value,
        CollectionStatus.PARTIAL.value,
        CollectionStatus.FAILED.value,
        CollectionStatus.CANCELLED.value,
    }:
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


@dataclass
class FundCollectionPublication:
    database: StrategyDatabase
    registry: DimensionRegistry
    equity_collection: MarketDataCollectionCoordinator
    lock: RLock
    collection_time: Callable[[], datetime]

    def refresh_candidate(self, job_id: str) -> PortfolioCandidate | None:
        with self.lock, self.database.session() as session:
            job = lock_fund_job(session, job_id)
            if job is None:
                return None
            return self.recompute_candidate(session, job)

    def recompute_candidate(
        self,
        session: Session,
        job: MarketDataCollectionJob,
    ) -> PortfolioCandidate | None:
        """Persist readiness in the caller's transaction, without acquisition."""
        checkpoint = parse_fund_checkpoint(job)
        try:
            candidate = self.propose_candidate(
                session,
                job,
                checkpoint=checkpoint,
            )
        except (CollectionJobError, IncompleteBundleError, BundleIntegrityError, ValueError) as exc:
            checkpoint.pop("publication_candidate", None)
            checkpoint["publication"] = {
                "status": "blocked",
                "error_code": "collection_freeze_candidate_incomplete",
                "error_message": str(exc),
                "updated_at": timestamp_iso(self.collection_time()),
            }
            job.checkpoint_json = checkpoint
            return None
        checkpoint["publication_candidate"] = candidate
        if parse_publication_status(checkpoint) != "published":
            checkpoint["publication"] = {
                "status": "pending_confirmation",
                "proposal_hash": candidate["proposal_hash"],
                "updated_at": timestamp_iso(self.collection_time()),
            }
        job.checkpoint_json = checkpoint
        return candidate

    def propose_candidate(
        self,
        session: Session,
        job: MarketDataCollectionJob,
        *,
        checkpoint: Mapping[str, Any],
    ) -> PortfolioCandidate:
        if job.status not in {
            CollectionStatus.SUCCEEDED.value,
            CollectionStatus.PARTIAL.value,
            CollectionStatus.FAILED.value,
        }:
            raise CollectionJobError(
                "collection_freeze_not_ready",
                "基金采集任务尚未完成，不能确认冻结",
                status_code=409,
            )
        symbols = parse_portfolio_symbols(checkpoint)
        window = FreezeWindow.from_db(checkpoint.get("publication_candidate"), job.completed_at)
        parent = propose_parent(
            BundlePublisher(MarketDataRepository(session), registry=self.registry),
            job,
            window,
            checkpoint.get("parent_snapshot_id"),
        )
        holdings, gap_reasons = propose_holdings(
            BundlePublisher(MarketDataRepository(session), registry=self.equity_collection.registry),
            symbols,
            job.start_date,
            window,
        )
        bundles = [parent, *holdings]
        proposal_payload: PortfolioPayload = {
            "version": "market-data-freeze-proposal-v1",
            "job_id": job.id,
            "evaluated_at": window.evaluated_at.isoformat(),
            "bundles": bundles,
        }
        missing_dimensions = sorted(
            {
                f"{bundle['symbol']}:{dimension}"
                for bundle in bundles
                for dimension in bundle["missing_dimensions"]
            }
        )
        degraded = any(bundle_proposal_requires_degraded_ack(item) for item in bundles)
        return {
            **proposal_payload,
            "proposal_hash": canonical_hash(proposal_payload),
            "bundle_count": len(bundles),
            "missing_dimensions": missing_dimensions,
            "gap_reasons": sorted(gap_reasons),
            "degraded": degraded,
            "quality": "degraded" if degraded else "strict",
        }

    def confirm_freeze(
        self,
        job_id: str,
        *,
        proposal_hash: str,
        acknowledge_degraded: bool,
        published_by: str,
    ) -> dict[str, object]:
        with self.lock, self.database.session() as session:
            job = lock_fund_job(session, job_id)
            if job is None:
                raise CollectionJobError(
                    "collection_job_not_found",
                    "未找到基金持仓扩展任务",
                    status_code=404,
                )
            checkpoint = parse_fund_checkpoint(job)
            publication = parse_publication(checkpoint)
            if publication.get("status") == "published":
                if str(proposal_hash) != str(publication.get("proposal_hash") or ""):
                    raise CollectionJobError(
                        "collection_freeze_proposal_changed",
                        "该任务已按另一冻结候选发布，提交的 proposal_hash 不匹配",
                        status_code=409,
                    )
                return publication
            if parse_agent_recovery(checkpoint).get("status") in {
                "queued",
                "running",
                "cancelling",
            }:
                raise CollectionJobError(
                    "collection_freeze_recovery_running",
                    "前十大持仓 Agent 补采尚未结束，不能确认冻结",
                    status_code=409,
                )
            candidate = self.propose_candidate(session, job, checkpoint=checkpoint)
            verify_candidate(candidate, proposal_hash, acknowledge_degraded)
            published = self.publish_portfolio(session, job, candidate, published_by)
            return self.record_publication(session, job, checkpoint, candidate, published, published_by)

    def publish_portfolio(
        self,
        session: Session,
        job: MarketDataCollectionJob,
        candidate: PortfolioCandidate,
        published_by: str,
    ) -> list[dict[str, str]]:
        evaluated_at = parse_freeze_time(candidate["evaluated_at"], fallback=job.completed_at)
        repository = MarketDataRepository(session)
        # A fund freezes eleven Bundle scopes in one transaction. Two
        # portfolios can overlap while listing their holdings in opposite
        # order, so acquiring locks in proposal order can deadlock on
        # PostgreSQL. Pre-lock every parent/holding scope by one global key;
        # the individual publishers then only re-enter locks already held.
        for (
            contract_version,
            symbol,
            market,
            bundle_as_of,
        ) in publication_lock_scopes(candidate):
            repository.lock_snapshot_scope_for_publication(
                symbol=symbol,
                market=market,
                as_of_date=bundle_as_of,
                contract_version=contract_version,
            )
        fund_publisher = BundlePublisher(repository, registry=self.registry)
        equity_publisher = BundlePublisher(repository, registry=self.equity_collection.registry)
        published: list[dict[str, str]] = []
        try:
            for proposal in candidate["bundles"]:
                publisher = fund_publisher if proposal["asset_role"] == "fund" else equity_publisher
                bundle = publisher.publish(
                    symbol=proposal["symbol"],
                    market=proposal["market"],
                    as_of_date=date.fromisoformat(proposal["as_of_date"]),
                    cutoff_at=parse_freeze_time(proposal["cutoff_at"], fallback=evaluated_at),
                    exchange_timezone=proposal["exchange_timezone"],
                    published_by=published_by,
                    now=evaluated_at,
                    allow_degraded=bool(proposal["degraded"]),
                    expected_manifest_hash=proposal["manifest_hash"],
                )
                published.append(
                    {
                        "asset_role": proposal["asset_role"],
                        "symbol": proposal["symbol"],
                        "as_of_date": proposal["as_of_date"],
                        "bundle_id": bundle.id,
                        "manifest_hash": bundle.manifest_hash,
                    }
                )
        except (IncompleteBundleError, BundleIntegrityError, ValueError) as exc:
            raise CollectionJobError(
                "collection_freeze_proposal_changed",
                "冻结候选在发布前发生变化，父基金及持仓 Bundle 均未发布",
                status_code=409,
            ) from exc
        return published

    def record_publication(
        self,
        session: Session,
        job: MarketDataCollectionJob,
        checkpoint: dict[str, object],
        candidate: PortfolioCandidate,
        published: list[dict[str, str]],
        published_by: str,
    ) -> dict[str, object]:
        parent_bundle = next(item for item in published if item["asset_role"] == "fund")
        stock_bundles = {
            item["symbol"]: {
                "bundle_id": item["bundle_id"],
                "manifest_hash": item["manifest_hash"],
            }
            for item in published
            if item["asset_role"] == "holding"
        }
        confirmed_at = self.collection_time()
        publication: dict[str, object] = {
            "status": "published",
            "proposal_hash": candidate["proposal_hash"],
            "confirmed_at": confirmed_at.isoformat(),
            "confirmed_by": published_by,
            "bundles": published,
        }
        checkpoint.update(
            {
                "parent_bundle_id": parent_bundle["bundle_id"],
                "parent_bundle_hash": parent_bundle["manifest_hash"],
                "stock_bundles_by_symbol": stock_bundles,
                "publication_candidate": candidate,
                "publication": publication,
            }
        )
        job.checkpoint_json = checkpoint
        task = parent_task(session, job.id)
        task.checkpoint_json = {
            **parse_task_checkpoint(task),
            "parent_bundle_id": parent_bundle["bundle_id"],
        }
        job.updated_at = confirmed_at
        return publication
