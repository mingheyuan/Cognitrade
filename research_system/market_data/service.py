from __future__ import annotations

"""Application facade for the database-first market-data center.

Every read method is side-effect free. External acquisition is reachable only
through an explicit collection job or an explicitly enabled subscription tick.
"""

import os
from collections.abc import Mapping
from datetime import UTC, datetime
from typing import Any

from sqlalchemy.exc import OperationalError

from research_system.common.records import parse_values
from research_system.market_data import service_collection, service_inputs
from research_system.market_data.bundles import (
    BundleIntegrityError,
    BundlePublisher,
    CompanyProfileDependencyError,
    IncompleteBundleError,
)
from research_system.market_data.collection import (
    EQUITY_COLLECTION_JOB_TYPES,
    CollectionJobError,
    MarketDataCollectionCoordinator,
)
from research_system.market_data.dimension_contracts import (
    DEFAULT_DIMENSION_REGISTRY,
    DimensionRegistry,
)
from research_system.market_data.fund_holding_collection import (
    FUND_HOLDING_JOB_TYPE,
    FUND_MARKET,
    FundHoldingCollectionCoordinator,
)
from research_system.market_data.fund_holdings_contracts import (
    FUND_TOP_HOLDINGS_REGISTRY,
)
from research_system.market_data.ingestion import (
    SnapshotIngestionError,
    SnapshotIngestionService,
)
from research_system.market_data.instruments import (
    SecurityIdentityError,
    SecurityIdentityResolver,
)
from research_system.market_data.models import (
    MarketDataCollectionJob,
)
from research_system.market_data.providers import MarketDataProviderCatalog
from research_system.market_data.recovery import MarketDataRecoveryScheduler
from research_system.market_data.report_inputs import (
    DatabaseReportInputGateway,
    ReportInputError,
)
from research_system.market_data.repository import MarketDataRepository
from research_system.market_data.service_conflicts import ConflictDecision
from research_system.market_data.service_inputs import (
    MarketDataServiceError,
    parse_asset_type,
    parse_market_scope,
    parse_market_timestamp,
)
from research_system.market_data.service_interfaces import (
    automatic_collection_enabled,
    collection_concurrency,
)
from research_system.market_data.service_queries import MarketDataQueries
from research_system.market_data.service_reports import ReportManifestInput
from research_system.market_data.subscriptions import (
    MarketDataSubscriptionScheduler,
    MarketDataSubscriptionService,
    SubscriptionError,
)
from research_system.persistence.database import StrategyDatabase
from research_system.runtime.platform.settings import Settings

# Keep named parser imports available without changing the service's wildcard exports.
parse_market_date = service_inputs.parse_market_date
parse_market_symbol = service_inputs.parse_market_symbol

FUND_MULTIDAY_MAX_TRADING_DAYS_MISSING_OR_STALE = service_collection.MAX_TRADING_DAYS_MISSING_OR_STALE
FUND_MULTIDAY_MAX_TRADING_DAYS_FORCE_ALL = service_collection.MAX_TRADING_DAYS_FORCE_ALL
FUND_MULTIDAY_MAX_CALENDAR_SPAN_DAYS = service_collection.MAX_CALENDAR_SPAN_DAYS


class MarketDataCenterService(MarketDataQueries):
    """Stable API over PIT storage, acquisition, subscriptions and reports."""

    def __init__(
        self,
        database: StrategyDatabase,
        settings: Settings,
        *,
        registry: DimensionRegistry = DEFAULT_DIMENSION_REGISTRY,
        collection: MarketDataCollectionCoordinator | None = None,
        fund_collection: FundHoldingCollectionCoordinator | None = None,
        identity_resolver: SecurityIdentityResolver | None = None,
        providers: MarketDataProviderCatalog | None = None,
    ) -> None:
        self.database = database
        self.settings = settings
        self.registry = registry
        raw_bg = os.environ.get("COGNITRADE_MARKET_DATA_MAX_BACKGROUND_JOBS")
        bg_jobs = max(1, min(int(raw_bg), 4)) if raw_bg and raw_bg.strip() else 1
        self.collection = collection or MarketDataCollectionCoordinator(
            database, registry=registry, settings=settings, max_background_jobs=bg_jobs
        )
        self.fund_registry = FUND_TOP_HOLDINGS_REGISTRY
        self.fund_collection = fund_collection or FundHoldingCollectionCoordinator(
            database,
            equity_collection=self.collection,
            registry=self.fund_registry,
        )
        if identity_resolver is None:
            from research_system.runtime.domain_packs.finance import finance

            identity_resolver = SecurityIdentityResolver(finance.fund_master())
        self.identity_resolver = identity_resolver
        self.providers = providers or MarketDataProviderCatalog(settings)
        self.subscriptions = MarketDataSubscriptionService(
            database,
            self.collection,
            automatic_collection_enabled=automatic_collection_enabled(settings),
            registry=registry,
            markets=("CN_EQUITY", "HK_EQUITY", "US_EQUITY"),
        )
        self.subscription_scheduler = MarketDataSubscriptionScheduler(self.subscriptions)
        self.fund_subscriptions = MarketDataSubscriptionService(
            database,
            self.fund_collection,
            automatic_collection_enabled=automatic_collection_enabled(settings),
            registry=self.fund_registry,
            markets=(FUND_MARKET,),
        )
        self.fund_subscription_scheduler = MarketDataSubscriptionScheduler(
            self.fund_subscriptions
        )
        self.recovery_scheduler = MarketDataRecoveryScheduler(
            self.collection,
            self.fund_collection,
            resume_subscription_jobs=automatic_collection_enabled(settings),
        )
        self.report_gateway = DatabaseReportInputGateway(database, runtime_settings=settings)

    # Explicit collection jobs --------------------------------------------------------
    def resolve_instrument(
        self,
        *,
        query: str,
        asset_family: str = "auto",
        allow_network: bool = False,
    ) -> dict[str, Any]:
        declared = parse_asset_type(asset_family)
        resolver_kwargs = {
            "asset_type": declared,
            "fund_type": "fund" if asset_family == "fund" else None,
            "query": query,
        }
        try:
            identities = self.identity_resolver.resolve_candidates(
                query,
                allow_network=allow_network,
                **resolver_kwargs,
            )
        except SecurityIdentityError as exc:
            raise MarketDataServiceError(exc.code, exc.message, status_code=422) from exc
        rows = [identity.model_dump(mode="json") for identity in identities]
        ambiguous = len(rows) != 1
        return {
            "query": str(query or "").strip(),
            "candidates": rows,
            "resolved": None if ambiguous else rows[0],
            "ambiguous": ambiguous,
        }

    def create_collection_job(
        self,
        *,
        tenant_id: str,
        user_id: str,
        actor_id: str,
        request: Mapping[str, Any],
    ) -> dict[str, Any]:
        try:
            targets = service_collection.CollectionTargets.from_request(
                request, self._resolve_collection_identity
            )
            requested_concurrency = request.get("max_concurrency")
            concurrency = int(
                collection_concurrency(self.settings)
                if requested_concurrency is None
                else requested_concurrency
            )
            if not 1 <= concurrency <= 5:
                raise MarketDataServiceError(
                    "collection_concurrency_invalid",
                    "采集并发必须在 1 到 5 之间",
                    status_code=422,
                )
            if targets.is_fund:
                fund_code = targets.parse_fund_code(request)
                fund = service_collection.FundCollectionRequest(
                    tenant_id=tenant_id,
                    user_id=user_id,
                    actor_id=actor_id,
                    fund_code=fund_code,
                    start_date=targets.start_date,
                    end_date=targets.end_date,
                    mode=str(request.get("mode") or "missing_or_stale"),
                    max_concurrency=concurrency,
                )
                if targets.start_date == targets.end_date:
                    return self.fund_collection.create_job(
                        **fund.job_args(targets.start_date)
                    )
                return fund.schedule(self.database, self.fund_collection)
            return self.collection.create_job(
                tenant_id=tenant_id,
                user_id=user_id,
                actor_id=actor_id,
                symbols=request["symbols"],
                start_date=targets.start_date,
                end_date=targets.end_date,
                dimensions=request.get("dimensions", "all"),
                mode=str(request.get("mode") or "missing_or_stale"),
                max_concurrency=concurrency,
                publish_when_complete=False,
                include_research_archive=request.get("include_research_archive"),
                **(
                    {
                        "research_document_requests": request[
                            "research_document_requests"
                        ]
                    }
                    if request.get("research_document_requests")
                    else {}
                ),
            )
        except CollectionJobError as exc:
            raise MarketDataServiceError(
                exc.code, exc.message, status_code=exc.status_code
            ) from exc

    def get_collection_job(
        self, job_id: str, *, tenant_id: str, user_id: str
    ) -> dict[str, Any]:
        return self._collection_job_payload(
            job_id,
            job_type=self._owned_job_type(job_id, tenant_id=tenant_id, user_id=user_id),
            tenant_id=tenant_id,
            user_id=user_id,
        )

    def retry_failed(
        self,
        job_id: str,
        *,
        tenant_id: str,
        user_id: str,
        actor_id: str,
        symbols: list[str] | None = None,
        dimensions: list[str] | None = None,
    ) -> dict[str, Any]:
        try:
            coordinator = self._coordinator_for_job(
                job_id, tenant_id=tenant_id, user_id=user_id
            )
            return coordinator.retry_failed(
                job_id,
                tenant_id=tenant_id,
                user_id=user_id,
                actor_id=actor_id,
                symbols=symbols,
                dimensions=dimensions,
            )
        except CollectionJobError as exc:
            raise MarketDataServiceError(exc.code, exc.message, status_code=exc.status_code) from exc

    def confirm_collection_freeze(
        self,
        job_id: str,
        *,
        tenant_id: str,
        user_id: str,
        actor_id: str,
        proposal_hash: str,
        acknowledge_degraded: bool = False,
    ) -> dict[str, Any]:
        try:
            coordinator = self._coordinator_for_job(
                job_id, tenant_id=tenant_id, user_id=user_id
            )
            return coordinator.confirm_freeze(
                job_id,
                tenant_id=tenant_id,
                user_id=user_id,
                actor_id=actor_id,
                proposal_hash=proposal_hash,
                acknowledge_degraded=acknowledge_degraded,
            )
        except CollectionJobError as exc:
            raise MarketDataServiceError(
                exc.code, exc.message, status_code=exc.status_code, details=exc.details
            ) from exc

    def start_collection_agent_recovery(
        self,
        job_id: str,
        *,
        tenant_id: str,
        user_id: str,
        actor_id: str,
    ) -> dict[str, Any]:
        try:
            coordinator = self._coordinator_for_job(
                job_id, tenant_id=tenant_id, user_id=user_id
            )
            return coordinator.start_agent_recovery(
                job_id,
                tenant_id=tenant_id,
                user_id=user_id,
                actor_id=actor_id,
            )
        except CollectionJobError as exc:
            raise MarketDataServiceError(
                exc.code, exc.message, status_code=exc.status_code
            ) from exc

    def cancel_collection_job(
        self, job_id: str, *, tenant_id: str, user_id: str, actor_id: str
    ) -> dict[str, Any]:
        try:
            coordinator = self._coordinator_for_job(
                job_id, tenant_id=tenant_id, user_id=user_id
            )
            return coordinator.cancel(
                job_id, tenant_id=tenant_id, user_id=user_id, actor_id=actor_id
            )
        except CollectionJobError as exc:
            raise MarketDataServiceError(exc.code, exc.message, status_code=exc.status_code) from exc

    # Manual evidence, revocation and conflict decisions ------------------------------
    def create_manual_snapshot(
        self,
        *,
        tenant_id: str,
        user_id: str,
        actor_id: str,
        request: Mapping[str, Any],
    ) -> dict[str, Any]:
        del tenant_id, user_id
        now = datetime.now(UTC)
        symbol = parse_market_symbol(request.get("symbol"))
        market, exchange_timezone = parse_market_scope(symbol, str(request.get("market") or ""))
        registry = self._registry_for_market(market)
        manual = service_inputs.ManualSnapshotInput.from_request(request, actor_id, now)
        try:
            ingest = manual.parse_ingest(
                symbol=symbol, market=market, exchange_timezone=exchange_timezone,
                contract_version=registry.contract_version,
            )
            with self.database.session() as session:
                row = SnapshotIngestionService(
                    MarketDataRepository(session), registry=registry
                ).ingest(ingest)
                if row.status != ingest.status.value:
                    errors = parse_values((row.validation_json or {}).get("errors"))
                    raise SnapshotIngestionError(
                        "; ".join(str(item) for item in errors)
                        or "manual snapshot failed strict validation"
                    )
                return self._snapshot_payload(session, row, detailed=True)
        except (ValueError, KeyError) as exc:
            raise MarketDataServiceError(
                "manual_snapshot_validation_failed",
                f"人工快照未通过严格契约校验：{exc}",
                status_code=422,
            ) from exc

    def revoke_snapshot(
        self,
        snapshot_id: str,
        *,
        actor_id: str,
        reason: str,
        superseded_by_id: str | None = None,
    ) -> dict[str, Any]:
        try:
            with self.database.session() as session:
                repository = MarketDataRepository(session)
                row = repository.revoke_snapshot(
                    snapshot_id,
                    reason=reason,
                    revoked_by=actor_id,
                    superseded_by_id=superseded_by_id,
                )
                return self._snapshot_payload(session, row, detailed=True)
        except KeyError as exc:
            raise MarketDataServiceError(
                "market_data_snapshot_not_found", "未找到行情快照", status_code=404
            ) from exc
        except ValueError as exc:
            raise MarketDataServiceError("snapshot_revoke_invalid", str(exc), status_code=409) from exc

    def resolve_conflict(
        self,
        conflict_id: str,
        *,
        actor_id: str,
        request: Mapping[str, Any],
    ) -> dict[str, Any]:
        decision = ConflictDecision.from_request(request)
        try:
            with self.database.session() as session:
                row = decision.apply(MarketDataRepository(session), conflict_id, actor_id)
                return self._conflict_payload(row)
        except KeyError as exc:
            raise MarketDataServiceError(
                "market_data_conflict_not_found", "未找到数据冲突", status_code=404
            ) from exc
        except ValueError as exc:
            raise MarketDataServiceError(
                "conflict_resolution_invalid",
                "冲突决议与候选快照范围不一致",
                status_code=409,
            ) from exc
        except OperationalError as exc:
            raise MarketDataServiceError(
                "conflict_resolution_concurrent",
                "冲突正在被另一事务决议，请刷新后重试",
                status_code=409,
            ) from exc

    # Immutable Bundles ---------------------------------------------------------------
    def publish_bundle(self, *, actor_id: str, request: Mapping[str, Any]) -> dict[str, Any]:
        symbol = parse_market_symbol(request.get("symbol"))
        market, exchange_timezone = parse_market_scope(symbol, str(request.get("market") or ""))
        registry = self._registry_for_market(market)
        try:
            with self.database.session() as session:
                row = BundlePublisher(
                    MarketDataRepository(session), registry=registry
                ).publish(
                    symbol=symbol,
                    market=market,
                    as_of_date=parse_market_date(request.get("as_of_date")),
                    cutoff_at=(
                        parse_market_timestamp(request.get("cutoff_at"), "cutoff_at")
                        if request.get("cutoff_at")
                        else None
                    ),
                    exchange_timezone=exchange_timezone,
                    published_by=actor_id,
                )
                return self._bundle_payload(session, row, include_items=True)
        except CompanyProfileDependencyError as exc:
            raise MarketDataServiceError(
                "market_data_input_version_pending",
                "输入版本待补齐：公司信息已更新，相关数据尚未按同一版本重建",
                status_code=409,
                details={"company_profile_dependencies": exc.company_profile_dependencies},
            ) from exc
        except IncompleteBundleError as exc:
            raise MarketDataServiceError(
                "market_data_bundle_incomplete",
                "22 个 UZI 采集槽尚未形成完整日级快照，不能发布 Bundle",
                status_code=409,
                details={
                    "missing_dimensions": exc.missing_dimensions,
                    "blocked_dimensions": exc.blocked_dimensions,
                    "coverage": exc.coverage.model_dump(mode="json"),
                },
            ) from exc
        except (BundleIntegrityError, ValueError) as exc:
            raise MarketDataServiceError(
                "market_data_bundle_invalid", str(exc), status_code=409
            ) from exc

    # Subscriptions and provider capability -------------------------------------------
    def list_subscriptions(self, **kwargs: Any) -> dict[str, Any]:
        return self.subscriptions.list(**kwargs)

    def upsert_subscription(
        self,
        *,
        symbol: str,
        tenant_id: str,
        user_id: str,
        actor_id: str,
        request: Mapping[str, Any],
    ) -> dict[str, Any]:
        try:
            resolved_market, exchange_timezone = parse_market_scope(
                symbol, str(request.get("market") or "")
            )
            requested_timezone = str(request.get("timezone") or "").strip()
            if requested_timezone and requested_timezone != exchange_timezone:
                raise MarketDataServiceError(
                    "subscription_timezone_market_mismatch",
                    f"{resolved_market} 必须使用交易所时区 {exchange_timezone}",
                    status_code=422,
                )
            subscription_service = (
                self.fund_subscriptions
                if resolved_market == FUND_MARKET
                else self.subscriptions
            )
            if resolved_market == FUND_MARKET:
                identity = self._resolve_collection_identity(symbol, asset_family="fund")
                symbol = identity.code
            return subscription_service.upsert(
                tenant_id=tenant_id,
                user_id=user_id,
                actor_id=actor_id,
                symbol=symbol,
                market=resolved_market,
                exchange_timezone=exchange_timezone,
                enabled=bool(request.get("enabled", False)),
                dimensions=request.get("dimensions", "all"),
                local_time=str(request.get("local_time") or "23:15"),
                max_concurrency=(
                    collection_concurrency(self.settings)
                    if request.get("max_concurrency") is None
                    else int(request["max_concurrency"])
                ),
            )
        except SubscriptionError as exc:
            raise MarketDataServiceError(exc.code, exc.message, status_code=exc.status_code) from exc

    def list_providers(self) -> dict[str, Any]:
        items = [self._provider_payload(row) for row in self.providers.list()]
        return {"items": items, "total_count": len(items), "limit": len(items), "offset": 0}

    def test_provider(self, provider_id: str) -> dict[str, Any]:
        payload = self.providers.test_configuration(provider_id)
        if payload.get("status") == "unknown_provider":
            raise MarketDataServiceError(
                "market_data_provider_not_found", "未登记该数据源", status_code=404
            )
        return self._provider_payload(payload)

    # Report manifest -----------------------------------------------------------------
    def create_report_manifest(
        self,
        *,
        tenant_id: str,
        user_id: str,
        actor_id: str,
        request: Mapping[str, Any],
    ) -> dict[str, Any]:
        inputs = ReportManifestInput.from_request(
            request, actor_id, self.database, self.fund_registry
        )
        try:
            return dict(
                self.report_gateway.freeze_report_manifest(
                    symbols=inputs.symbols,
                    as_of_date=inputs.as_of_date,
                    tenant_id=tenant_id,
                    user_id=user_id,
                    workflow_pins=inputs.workflow_pins,
                    context=inputs.context,
                )
            )
        except ReportInputError as exc:
            raise MarketDataServiceError(exc.code, str(exc), status_code=409) from exc

    def start(self) -> None:
        # Resumes only previously persisted explicit work; it never creates a
        # new job unless both the global switch and a subscription are enabled.
        self.collection.resume_pending(
            resume_subscription_jobs=automatic_collection_enabled(self.settings)
        )
        self.fund_collection.resume_pending(
            resume_subscription_jobs=automatic_collection_enabled(self.settings)
        )
        # A process can die just after renewing a lease. The startup pass must
        # not steal it, so keep scanning and reclaim it after expiry.
        self.recovery_scheduler.start()
        self.subscription_scheduler.start()
        self.fund_subscription_scheduler.start()

    def close(self) -> None:
        self.recovery_scheduler.stop()
        self.subscription_scheduler.stop()
        self.fund_subscription_scheduler.stop()
        self.fund_collection.close()
        self.collection.close()

    def _resolve_collection_identity(self, symbol: str, *, asset_family: str):
        declared = parse_asset_type(asset_family)
        try:
            resolver_kwargs = {
                "asset_type": declared,
                "fund_type": "fund" if asset_family == "fund" else None,
                "query": symbol,
            }
            identities = self.identity_resolver.resolve_candidates(
                symbol,
                # Creating a job is the explicit acquisition boundary. Auto
                # mode must consult the fund catalog before choosing a contract;
                # declared equity/fund identities remain fully deterministic.
                allow_network=asset_family == "auto",
                **resolver_kwargs,
            )
        except SecurityIdentityError as exc:
            raise MarketDataServiceError(exc.code, exc.message, status_code=422) from exc
        if len(identities) != 1:
            raise MarketDataServiceError(
                "security_identity_ambiguous",
                f"证券代码 {symbol} 同时匹配股票与基金；请显式指定 asset_family",
                status_code=422,
                details={
                    "candidates": [
                        identity.model_dump(mode="json") for identity in identities
                    ]
                },
            )
        return identities[0]

    def _owned_job_type(self, job_id: str, *, tenant_id: str, user_id: str) -> str:
        with self.database.session() as session:
            row = session.get(MarketDataCollectionJob, job_id)
            if row is None or row.tenant_id != tenant_id or row.user_id != user_id:
                raise MarketDataServiceError(
                    "collection_job_not_found", "未找到采集任务", status_code=404
                )
            return row.job_type

    def _coordinator_for_job(self, job_id: str, *, tenant_id: str, user_id: str):
        job_type = self._owned_job_type(job_id, tenant_id=tenant_id, user_id=user_id)
        if job_type == FUND_HOLDING_JOB_TYPE:
            return self.fund_collection
        if job_type in EQUITY_COLLECTION_JOB_TYPES:
            return self.collection
        raise MarketDataServiceError(
            "collection_job_type_unsupported",
            f"不支持的采集任务类型：{job_type}",
            status_code=409,
        )

    def _collection_job_payload(
        self,
        job_id: str,
        *,
        job_type: str,
        tenant_id: str,
        user_id: str,
    ) -> dict[str, Any]:
        try:
            coordinator = (
                self.fund_collection
                if job_type == FUND_HOLDING_JOB_TYPE
                else self.collection
            )
            payload = dict(
                coordinator.get_job(job_id, tenant_id=tenant_id, user_id=user_id)
            )
        except CollectionJobError as exc:
            raise MarketDataServiceError(exc.code, exc.message, status_code=exc.status_code) from exc
        if job_type in EQUITY_COLLECTION_JOB_TYPES:
            payload.setdefault("asset_family", "equity")
            payload.setdefault("top_n", None)
            payload.setdefault("expanded_holdings", [])
            payload.setdefault("child_collection_job_ids", [])
        payload.setdefault("scoped_retry_supported", True)
        return payload

    @staticmethod
    def _provider_payload(row: Mapping[str, Any]) -> dict[str, Any]:
        payload = dict(row)
        configured = bool(payload.get("configured"))
        payload.setdefault(
            "label",
            payload.get("display_name")
            or payload.get("vendor_name")
            or payload.get("provider_id"),
        )
        payload["installed"] = bool(payload.get("dependency_installed", True))
        payload["healthy"] = payload.get("ok") if "ok" in payload else None
        payload.setdefault("capabilities", payload.get("dims") or payload.get("domains") or [])
        missing = []
        if not payload.get("dependency_installed", True):
            missing.append(str(payload.get("dependency") or "dependency"))
        if not payload.get("credential_configured", True):
            missing.append("credential")
        if not payload.get("policy_enabled", True):
            missing.append("explicit policy authorization")
        payload["configured"] = configured
        payload["missing_requirements"] = missing
        return payload


__all__ = ["MarketDataCenterService", "MarketDataServiceError"]
