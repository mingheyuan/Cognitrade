"""Propose and confirm immutable collection bundles under the equity job lock."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from datetime import UTC, date, datetime
from threading import RLock
from typing import Any, TypedDict, cast
from zoneinfo import ZoneInfo

from sqlalchemy.orm import Session

from research_system.common.records import parse_record, parse_values
from research_system.common.timeutil import timestamp_utc
from research_system.market_data.bundles import (
    BundleIntegrityError,
    BundlePublisher,
    CompanyProfileDependencyError,
    IncompleteBundleError,
)
from research_system.market_data.collection_jobs import (
    CollectionJobError,
    market_scope,
)
from research_system.market_data.collection_store import lock_equity_job
from research_system.market_data.collection_tasks import date_range
from research_system.market_data.contracts import CollectionStatus, canonical_hash
from research_system.market_data.dimension_contracts import DimensionRegistry
from research_system.market_data.models import MarketDataCollectionJob
from research_system.market_data.repository import MarketDataRepository
from research_system.persistence.database import StrategyDatabase

DEPENDENCY_PENDING = "输入版本待补齐：公司信息已更新，相关数据尚未按同一版本重建"


class BundleProposal(TypedDict):
    symbol: str
    market: str
    as_of_date: str
    cutoff_at: str
    exchange_timezone: str
    degraded: bool
    manifest_hash: str
    missing_dimensions: list[str]


class FreezeReference(TypedDict):
    proposal_hash: str


class FreezePayload(TypedDict):
    version: str
    job_id: str
    evaluated_at: str
    bundles: list[BundleProposal]


class FreezeDecision(FreezeReference):
    degraded: bool


class FreezeCandidate(FreezeDecision, FreezePayload):
    bundle_count: int
    missing_dimensions: list[str]
    quality: str


def parse_freeze_time(value: object, *, fallback: datetime | None) -> datetime:
    if isinstance(value, str):
        # Legacy candidates replace every Z, including one in the date/time separator position.
        normalized = value.replace("Z", "+00:00")
        value = datetime.fromisoformat(normalized)
    resolved = value if isinstance(value, datetime) else fallback or datetime.now(UTC)
    return timestamp_utc(resolved)


@dataclass(frozen=True)
class FreezeWindow:
    evaluated_at: datetime
    cutoffs: Mapping[tuple[str, str], object]

    @classmethod
    def from_db(cls, baseline: Mapping[str, Any] | None, completed_at: datetime | None) -> FreezeWindow:
        saved = parse_record(baseline)
        evaluated_at = parse_freeze_time(saved.get("evaluated_at"), fallback=completed_at)
        cutoffs = {
            (str(item.get("symbol")), str(item.get("as_of_date"))): item.get("cutoff_at")
            for item in parse_values(saved.get("bundles"))
            if isinstance(item, Mapping)
        }
        return cls(evaluated_at, cutoffs)

    def cutoff_for(self, symbol: str, as_of: date, local_day: date) -> datetime | None:
        saved = self.cutoffs.get((symbol, as_of.isoformat()))
        if saved:
            return parse_freeze_time(saved, fallback=self.evaluated_at)
        return self.evaluated_at if as_of == local_day else None

    def propose_bundles(self, publisher: BundlePublisher, job: MarketDataCollectionJob) -> list[BundleProposal]:
        bundles: list[BundleProposal] = []
        for symbol in sorted(str(item).strip().upper() for item in (job.symbols_json or [])):
            market, exchange_timezone = market_scope(symbol)
            local_day = self.evaluated_at.astimezone(ZoneInfo(exchange_timezone)).date()
            for as_of in date_range(job.start_date, job.end_date):
                cutoff_at = self.cutoff_for(symbol, as_of, local_day)
                proposal = publisher.propose(
                    symbol=symbol, market=market, as_of_date=as_of,
                    cutoff_at=cutoff_at, exchange_timezone=exchange_timezone, now=self.evaluated_at,
                    allow_degraded=as_of != local_day,
                )
                # Keep the publisher's full manifest, including fields outside the confirmation contract.
                bundles.append(cast(BundleProposal, proposal))
        return bundles


def dependency_pending_error(exc: CompanyProfileDependencyError) -> CollectionJobError:
    return CollectionJobError(
        "collection_input_version_pending", DEPENDENCY_PENDING, status_code=409,
        details={"company_profile_dependencies": exc.company_profile_dependencies},
    )


def blocked_publication(exc: Exception) -> dict[str, object]:
    if isinstance(exc, CompanyProfileDependencyError):
        code, message = "collection_input_version_pending", DEPENDENCY_PENDING
        details = {"company_profile_dependencies": exc.company_profile_dependencies}
    else:
        code, message = "collection_freeze_candidate_incomplete", str(exc)
        details = {}
    return {
        "status": "blocked",
        "error_code": code,
        "error_message": message,
        **details,
        "updated_at": datetime.now(UTC).isoformat(),
    }


def verify_candidate(candidate: FreezeDecision, proposal_hash: str, acknowledge_degraded: bool) -> None:
    if str(proposal_hash) != candidate["proposal_hash"]:
        raise CollectionJobError(
            "collection_freeze_proposal_changed", "冻结候选已变化，请刷新任务并重新确认", status_code=409,
        )
    if candidate["degraded"] and not acknowledge_degraded:
        raise CollectionJobError(
            "collection_freeze_degraded_ack_required",
            "候选包含降级数据，必须明确确认降级披露后才能冻结",
            status_code=409,
        )


@dataclass
class CollectionPublication:
    database: StrategyDatabase
    registry: DimensionRegistry
    lock: RLock

    def refresh_candidate(self, job_id: str) -> FreezeReference | None:
        with self.lock, self.database.session() as session:
            job = lock_equity_job(session, job_id)
            if job is None:
                return None
            checkpoint = parse_record(job.checkpoint_json)
            if parse_record(checkpoint.get("publication")).get("status") == "published":
                saved = checkpoint.get("publication_candidate")
                return cast(FreezeReference, dict(saved)) if isinstance(saved, Mapping) else None
            try:
                candidate = self.propose_candidate(session, job, baseline=checkpoint.get("publication_candidate"))
            except (CollectionJobError, IncompleteBundleError, BundleIntegrityError, ValueError) as exc:
                checkpoint.pop("publication_candidate", None)
                checkpoint["publication"] = blocked_publication(exc)
                job.checkpoint_json = checkpoint
                return None
            checkpoint["publication_candidate"] = candidate
            checkpoint["publication"] = {
                "status": "pending_confirmation",
                "proposal_hash": candidate["proposal_hash"],
                "updated_at": datetime.now(UTC).isoformat(),
            }
            job.checkpoint_json = checkpoint
            return candidate

    def propose_candidate(
        self, session: Session, job: MarketDataCollectionJob, *, baseline: Mapping[str, Any] | None,
    ) -> FreezeCandidate:
        if job.status not in {
            CollectionStatus.SUCCEEDED.value, CollectionStatus.PARTIAL.value, CollectionStatus.FAILED.value,
        }:
            raise CollectionJobError("collection_freeze_not_ready", "采集任务尚未完成，不能确认冻结", status_code=409)
        window = FreezeWindow.from_db(baseline, job.completed_at)
        publisher = BundlePublisher(MarketDataRepository(session), registry=self.registry)
        bundles = window.propose_bundles(publisher, job)
        payload: FreezePayload = {
            "version": "market-data-freeze-proposal-v1",
            "job_id": job.id,
            "evaluated_at": window.evaluated_at.isoformat(),
            "bundles": bundles,
        }
        missing = sorted({
            f"{bundle['symbol']}:{dimension}"
            for bundle in bundles for dimension in bundle["missing_dimensions"]
        })
        degraded = any(bool(item["degraded"]) for item in bundles)
        return {
            **payload,
            "proposal_hash": canonical_hash(payload),
            "bundle_count": len(bundles),
            "missing_dimensions": missing,
            "degraded": degraded,
            "quality": "degraded" if degraded else "strict",
        }

    def confirm_freeze(
        self, job_id: str, *, proposal_hash: str, acknowledge_degraded: bool, published_by: str,
    ) -> dict[str, object]:
        with self.lock, self.database.session() as session:
            job = lock_equity_job(session, job_id)
            if job is None:
                raise CollectionJobError("collection_job_not_found", "未找到采集任务", status_code=404)
            checkpoint = parse_record(job.checkpoint_json)
            publication = parse_record(checkpoint.get("publication"))
            if publication.get("status") == "published":
                if str(proposal_hash) != str(publication.get("proposal_hash") or ""):
                    raise CollectionJobError(
                        "collection_freeze_proposal_changed",
                        "该任务已按另一冻结候选发布，请刷新任务查看已冻结版本",
                        status_code=409,
                    )
                return publication
            if parse_record(checkpoint.get("agent_recovery")).get("status") in {"queued", "running", "cancelling"}:
                raise CollectionJobError(
                    "collection_freeze_recovery_running", "Agent 补采尚未结束，不能确认冻结", status_code=409,
                )
            try:
                candidate = self.propose_candidate(session, job, baseline=checkpoint.get("publication_candidate"))
            except CompanyProfileDependencyError as exc:
                raise dependency_pending_error(exc) from exc
            verify_candidate(candidate, proposal_hash, acknowledge_degraded)
            published = self.publish_bundles(session, candidate, published_by)
            confirmed_at = datetime.now(UTC)
            publication = {
                "status": "published",
                "proposal_hash": candidate["proposal_hash"],
                "confirmed_at": confirmed_at.isoformat(),
                "confirmed_by": published_by,
                "bundles": published,
            }
            checkpoint["publication_candidate"] = candidate
            checkpoint["publication"] = publication
            job.checkpoint_json = checkpoint
            job.updated_at = confirmed_at
            return publication

    def publish_bundles(
        self, session: Session, candidate: FreezeCandidate, published_by: str,
    ) -> list[dict[str, str]]:
        evaluated_at = datetime.fromisoformat(candidate["evaluated_at"])
        publisher = BundlePublisher(MarketDataRepository(session), registry=self.registry)
        published: list[dict[str, str]] = []
        try:
            for proposal in candidate["bundles"]:
                bundle = publisher.publish(
                    symbol=proposal["symbol"], market=proposal["market"],
                    as_of_date=date.fromisoformat(proposal["as_of_date"]),
                    cutoff_at=parse_freeze_time(proposal["cutoff_at"], fallback=evaluated_at),
                    exchange_timezone=proposal["exchange_timezone"], published_by=published_by,
                    now=evaluated_at, allow_degraded=bool(proposal["degraded"]),
                    expected_manifest_hash=proposal["manifest_hash"],
                )
                published.append({
                    "symbol": proposal["symbol"], "as_of_date": proposal["as_of_date"],
                    "bundle_id": bundle.id, "manifest_hash": bundle.manifest_hash,
                })
        except CompanyProfileDependencyError as exc:
            raise dependency_pending_error(exc) from exc
        except (IncompleteBundleError, BundleIntegrityError, ValueError) as exc:
            raise CollectionJobError(
                "collection_freeze_proposal_changed",
                "冻结候选在发布前发生变化，请刷新后重试", status_code=409,
            ) from exc
        return published

    def publish_if_complete(
        self,
        *,
        symbol: str,
        market: str,
        exchange_timezone: str,
        as_of_date: date,
        published_by: str,
    ) -> str | None:
        now = datetime.now(UTC)
        local_today = now.astimezone(ZoneInfo(exchange_timezone)).date()
        cutoff_at = now if as_of_date == local_today else None
        try:
            with self.database.session() as session:
                publisher = BundlePublisher(
                    MarketDataRepository(session), registry=self.registry
                )
                bundle = publisher.publish(
                    symbol=symbol,
                    market=market,
                    as_of_date=as_of_date,
                    cutoff_at=cutoff_at,
                    exchange_timezone=exchange_timezone,
                    published_by=published_by,
                    now=now,
                    allow_degraded=as_of_date != local_today,
                )
                bundle_id: str | None = bundle.id
        except IncompleteBundleError:
            # A single-symbol publication has no bundle ID until all required inputs are ready.
            bundle_id = None
        return bundle_id
