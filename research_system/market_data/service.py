from __future__ import annotations

"""Application facade for the database-first market-data center.

Every read method is side-effect free. External acquisition is reachable only
through an explicit collection job or an explicitly enabled subscription tick.
"""

from collections.abc import Mapping
from datetime import date, datetime, timezone
from typing import Any

from pydantic import ValidationError
from sqlalchemy import select
from sqlalchemy.exc import OperationalError

from research_system.common.timeutil import as_aware_utc, to_iso
from research_system.market_data import service_collection, service_inputs
from research_system.market_data.bundles import (
    BundleIntegrityError,
    BundleMaterializer,
    BundlePublisher,
    CompanyProfileDependencyError,
    IncompleteBundleError,
)
from research_system.market_data.collection import (
    EQUITY_COLLECTION_JOB_TYPES,
    CollectionJobError,
    MarketDataCollectionCoordinator,
)
from research_system.market_data.contracts import EvidenceInput, SnapshotIngestInput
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
    validate_fund_top_holdings_payload,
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
    MarketDataConflict,
    MarketDataSnapshot,
)
from research_system.market_data.providers import MarketDataProviderCatalog
from research_system.market_data.recovery import MarketDataRecoveryScheduler
from research_system.market_data.report_inputs import (
    DatabaseReportInputGateway,
    ReportInputError,
)
from research_system.market_data.repository import MarketDataRepository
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
        self.collection = collection or MarketDataCollectionCoordinator(
            database, registry=registry, settings=settings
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
        now = datetime.now(timezone.utc)
        symbol = parse_market_symbol(request.get("symbol"))
        market, exchange_timezone = parse_market_scope(symbol, str(request.get("market") or ""))
        registry = self._registry_for_market(market)
        cutoff = parse_market_timestamp(request.get("cutoff_at"), "cutoff_at")
        published_at = parse_market_timestamp(request.get("published_at"), "published_at")
        if published_at > cutoff:
            raise MarketDataServiceError(
                "manual_snapshot_future_leak",
                "证据发布时间晚于所选 cutoff，不能写入该历史时点",
                status_code=409,
            )
        raw_evidence = list(request.get("evidence") or [])
        evidence: list[dict[str, Any]] = []
        for item in raw_evidence:
            if not isinstance(item, Mapping):
                raise MarketDataServiceError("manual_evidence_invalid", "人工证据格式无效")
            row = dict(item)
            row.update({"grade": "B", "is_manual": True})
            row.setdefault("immutable_proof", False)
            row.setdefault("published_at", published_at)
            row.setdefault("observed_at", now)
            evidence_published_at = parse_market_timestamp(
                row.get("published_at"), "evidence.published_at"
            )
            if evidence_published_at > cutoff:
                raise MarketDataServiceError(
                    "manual_snapshot_future_leak",
                    "存在首次公开时间晚于所选 cutoff 的人工证据，不能写入该历史时点",
                    status_code=409,
                )
            row["published_at"] = evidence_published_at
            metadata = dict(row.get("metadata") or {})
            metadata.update(
                {"manual_reason": str(request.get("reason") or ""), "entered_by": actor_id}
            )
            row["metadata"] = metadata
            evidence.append(row)
        field_sources = _field_sources(request.get("field_sources"), evidence)
        try:
            ingest = SnapshotIngestInput(
                symbol=symbol,
                market=market,
                exchange_timezone=exchange_timezone,
                dimension=str(request.get("dimension_id") or ""),
                contract_version=registry.contract_version,
                as_of_date=parse_market_date(request.get("as_of_date")),
                status=str(request.get("status") or ""),
                payload=dict(request.get("payload") or {}),
                effective_at=(
                    parse_market_timestamp(request.get("effective_at"), "effective_at")
                    if request.get("effective_at")
                    else published_at
                ),
                published_at=published_at,
                observed_at=now,
                ingested_at=now,
                source_version="manual-v1",
                source_priority=50,
                origin="manual",
                query_manifest=dict(request.get("query_manifest") or {}),
                validation={
                    "manual_reason": str(request.get("reason") or ""),
                    "entered_by": actor_id,
                    "requested_cutoff_at": cutoff.isoformat(),
                    "empty_reason": request.get("empty_reason"),
                },
                field_sources=field_sources,
                evidence=[EvidenceInput.model_validate(row) for row in evidence],
                observation_metadata={"entered_by": actor_id, "manual": True},
            )
            with self.database.session() as session:
                row = SnapshotIngestionService(
                    MarketDataRepository(session), registry=registry
                ).ingest(ingest)
                if row.status != ingest.status.value:
                    errors = list((row.validation_json or {}).get("errors") or [])
                    raise SnapshotIngestionError(
                        "; ".join(str(item) for item in errors)
                        or "manual snapshot failed strict validation"
                    )
                return self._snapshot_payload(session, row, detailed=True)
        except (ValidationError, SnapshotIngestionError, ValueError, KeyError) as exc:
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
        resolution = str(request.get("resolution") or "")
        selected = request.get("selected_snapshot_id")
        if resolution == "select_candidate" and not selected:
            raise MarketDataServiceError(
                "conflict_selection_missing", "选择候选快照时必须提供 selected_snapshot_id"
            )
        if resolution == "manual_override":
            raise MarketDataServiceError(
                "conflict_manual_snapshot_required",
                "人工覆盖必须先录入带 B 级证据的新快照，再选择该快照解决冲突",
                status_code=422,
            )
        payload = {
            "action": resolution,
            "selected_snapshot_id": selected,
            "manual_value": request.get("manual_value"),
            "reason": str(request.get("reason") or ""),
        }
        try:
            with self.database.session() as session:
                repository = MarketDataRepository(session)
                current = session.get(MarketDataConflict, conflict_id)
                if current is None:
                    raise KeyError(conflict_id)
                locked_scope = _lock_conflict_scope(session, current)
                current = next(
                    (item for item in locked_scope if item.id == conflict_id),
                    None,
                )
                if current is None:
                    raise KeyError(conflict_id)
                if resolution == "select_candidate":
                    candidate_ids = _conflict_candidate_ids(current)
                    if str(selected) not in candidate_ids:
                        raise MarketDataServiceError(
                            "conflict_candidate_invalid",
                            "selected_snapshot_id 不属于该冲突的候选集合",
                            status_code=422,
                        )
                    previous_winner = str(
                        (current.resolution_json or {}).get("selected_snapshot_id") or ""
                    )
                    if current.status != "open":
                        if previous_winner and previous_winner != str(selected):
                            raise MarketDataServiceError(
                                "conflict_winner_immutable",
                                "该事实冲突已完成整快照决议，不能反向选择另一候选",
                                status_code=409,
                            )
                        return self._conflict_payload(current)

                    candidates = _conflict_candidate_snapshots(
                        session, current, candidate_ids
                    )
                    selected_snapshot = candidates[str(selected)]
                    if selected_snapshot.revoked_at is not None:
                        raise MarketDataServiceError(
                            "conflict_candidate_revoked",
                            "不能选择已经撤销的候选快照",
                            status_code=409,
                        )
                    # A whole-snapshot decision is one atomic fact decision in
                    # v1. Resolve every open field conflict generated for the
                    # same candidate set so a later request cannot select the
                    # already-revoked loser on another field.
                    related = _related_open_conflicts(
                        locked_scope, current, candidate_ids
                    )
                    related_ids = [item.id for item in related]
                    payload["resolved_conflict_ids"] = related_ids
                    resolved_rows = repository.resolve_conflicts_atomically(
                        related_ids,
                        resolution=payload,
                        resolved_by=actor_id,
                    )
                    for candidate_id in sorted(candidate_ids - {str(selected)}):
                        repository.revoke_snapshot(
                            candidate_id,
                            reason=f"字段冲突 {conflict_id} 已选择另一候选：{request.get('reason')}",
                            revoked_by=actor_id,
                            superseded_by_id=str(selected),
                        )
                    resolved_current = next(
                        (item for item in resolved_rows if item.id == current.id),
                        None,
                    )
                    return self._conflict_payload(resolved_current or current)
                elif resolution == "mark_invalid":
                    if current.status != "open":
                        return self._conflict_payload(current)
                    invalid_snapshot_id = str(current.snapshot_id or "")
                    candidate_ids = _conflict_candidate_ids(current)
                    if not invalid_snapshot_id or invalid_snapshot_id not in candidate_ids:
                        raise MarketDataServiceError(
                            "conflict_candidate_invalid",
                            "待淘汰快照不属于该冲突的候选集合",
                            status_code=422,
                        )
                    candidates = _conflict_candidate_snapshots(
                        session, current, candidate_ids
                    )
                    winner_ids = candidate_ids - {invalid_snapshot_id}
                    if len(winner_ids) != 1:
                        raise MarketDataServiceError(
                            "conflict_mark_invalid_ambiguous",
                            "整快照 mark_invalid 必须恰好保留一个候选赢家",
                            status_code=409,
                        )
                    winner_id = next(iter(winner_ids))
                    if candidates[winner_id].revoked_at is not None:
                        raise MarketDataServiceError(
                            "conflict_candidate_revoked",
                            "冲突对手快照已经撤销，不能作为 mark_invalid 后的赢家",
                            status_code=409,
                        )
                    related = _related_open_conflicts(
                        locked_scope, current, candidate_ids
                    )
                    related_ids = [item.id for item in related]
                    payload.update(
                        {
                            "selected_snapshot_id": winner_id,
                            "invalid_snapshot_id": invalid_snapshot_id,
                            "resolved_conflict_ids": related_ids,
                        }
                    )
                    resolved_rows = repository.resolve_conflicts_atomically(
                        related_ids,
                        resolution=payload,
                        resolved_by=actor_id,
                    )
                    repository.revoke_snapshot(
                        invalid_snapshot_id,
                        reason=f"字段冲突 {conflict_id} 被标记无效：{request.get('reason')}",
                        revoked_by=actor_id,
                        superseded_by_id=winner_id,
                    )
                    resolved_current = next(
                        (item for item in resolved_rows if item.id == current.id),
                        None,
                    )
                    return self._conflict_payload(resolved_current or current)
                row = repository.resolve_conflict(
                    conflict_id, resolution=payload, resolved_by=actor_id
                )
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
        symbols = [parse_market_symbol(item) for item in request.get("symbols") or []]
        requested_report_kind = str(
            request.get("report_kind") or "single_stock"
        ).strip()
        context = {
            "report_kind": requested_report_kind,
            "markets": dict(request.get("market_by_symbol") or {}),
            "weights": dict(request.get("weights") or {}),
            "requested_by": actor_id,
            "requested_evaluation_at": (
                to_iso(parse_market_timestamp(request.get("evaluation_at"), "evaluation_at"))
                if request.get("evaluation_at")
                else None
            ),
        }
        asset_family = str(request.get("asset_family") or "equity").strip().lower()
        if asset_family == "fund":
            if requested_report_kind != "fund_top_holdings":
                raise MarketDataServiceError(
                    "fund_report_kind_mismatch",
                    "基金持仓入口必须使用 fund_top_holdings 报告类型",
                    status_code=422,
                )
            symbols, fund_context = self._fund_report_inputs(
                fund_symbols=symbols,
                fund_bundle_id=str(request.get("fund_bundle_id") or "").strip(),
                as_of_date=parse_market_date(request.get("as_of_date")),
            )
            context.update(fund_context)
        elif asset_family != "equity":
            raise MarketDataServiceError(
                "report_asset_family_invalid",
                "报告 asset_family 必须是 equity 或 fund",
                status_code=422,
            )
        elif requested_report_kind == "fund_top_holdings":
            raise MarketDataServiceError(
                "fund_report_dependency_required",
                "fund_top_holdings 必须通过基金入口并钉住父基金 Bundle",
                status_code=422,
            )
        try:
            return dict(
                self.report_gateway.freeze_report_manifest(
                    symbols=symbols,
                    as_of_date=parse_market_date(request.get("as_of_date")),
                    tenant_id=tenant_id,
                    user_id=user_id,
                    workflow_pins=dict(request.get("workflow_pins") or {}),
                    context=context,
                )
            )
        except ReportInputError as exc:
            raise MarketDataServiceError(exc.code, str(exc), status_code=409) from exc

    def _fund_report_inputs(
        self,
        *,
        fund_symbols: list[str],
        fund_bundle_id: str,
        as_of_date: date,
    ) -> tuple[list[str], dict[str, Any]]:
        if len(fund_symbols) != 1:
            raise MarketDataServiceError(
                "fund_report_single_parent_required",
                "基金十大持仓报告必须指定一只父基金",
                status_code=422,
            )
        if not fund_bundle_id:
            raise MarketDataServiceError(
                "fund_holding_bundle_required",
                "基金报告必须钉住已发布的基金持仓 Bundle",
                status_code=409,
            )
        with self.database.session() as session:
            repository = MarketDataRepository(session)
            bundle = repository.get_bundle(fund_bundle_id)
            if (
                bundle is None
                or bundle.status != "published"
                or bundle.invalidated_at is not None
            ):
                raise MarketDataServiceError(
                    "fund_holding_bundle_missing",
                    "基金持仓 Bundle 不存在或已经失效",
                    status_code=409,
                )
            if (
                bundle.market != FUND_MARKET
                or bundle.as_of_date != as_of_date
                or parse_market_symbol(bundle.symbol) != parse_market_symbol(fund_symbols[0]).split(".", 1)[0]
            ):
                raise MarketDataServiceError(
                    "fund_holding_bundle_scope_mismatch",
                    "基金持仓 Bundle 与基金代码或报告日期不一致",
                    status_code=409,
                )
            try:
                materialized = BundleMaterializer(
                    repository,
                    registry=self.fund_registry,
                ).materialize(bundle.id)
                payload = validate_fund_top_holdings_payload(
                    dict(materialized.snapshots[0].get("facts") or {})
                )
            except (BundleIntegrityError, ValueError, IndexError) as exc:
                raise MarketDataServiceError(
                    "fund_holding_bundle_invalid",
                    "基金持仓 Bundle 未通过 PIT 与十大持仓完整性校验",
                    status_code=409,
                ) from exc
            items = repository.list_bundle_items(bundle.id)
            if len(items) != 1:
                raise MarketDataServiceError(
                    "fund_holding_bundle_invalid",
                    "基金持仓 Bundle 槽位数不正确",
                    status_code=409,
                )
            dependency = {
                "dependency_kind": "fund_top_holdings",
                "bundle_id": bundle.id,
                "bundle_manifest_hash": bundle.manifest_hash,
                "snapshot_id": items[0].snapshot_id,
                "snapshot_content_hash": items[0].snapshot_content_hash,
            }
        holding_rows = [item.model_dump(mode="json") for item in payload.holdings]
        stock_symbols = [str(item["symbol"]) for item in holding_rows]
        return stock_symbols, {
            "report_kind": "fund_top_holdings",
            "markets": {symbol: "CN_EQUITY" for symbol in stock_symbols},
            "weights": {
                str(item["symbol"]): float(item["fund_weight_pct"])
                for item in holding_rows
            },
            "item_context": {
                str(item["symbol"]): {
                    "fund_code": payload.fund_code,
                    "fund_name": payload.fund_name,
                }
                for item in holding_rows
            },
            "bundle_dependencies": [dependency],
        }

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


def _conflict_candidate_ids(row: MarketDataConflict) -> set[str]:
    return {
        str(item.get("candidate_id") or "")
        for item in (row.candidate_values_json or [])
        if isinstance(item, Mapping) and str(item.get("candidate_id") or "")
    }


def _conflict_candidate_snapshots(
    session,
    conflict: MarketDataConflict,
    candidate_ids: set[str],
) -> dict[str, MarketDataSnapshot]:
    rows = list(
        session.scalars(
            select(MarketDataSnapshot)
            .where(MarketDataSnapshot.id.in_(sorted(candidate_ids)))
            .order_by(MarketDataSnapshot.id)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
    )
    candidates = {row.id: row for row in rows}
    if not candidate_ids or any(row is None for row in candidates.values()):
        raise MarketDataServiceError(
            "conflict_candidate_invalid",
            "冲突候选快照不存在或已损坏",
            status_code=422,
        )
    first = next(iter(candidates.values()))
    fact_scope = (
        conflict.symbol,
        conflict.market,
        conflict.dimension,
        conflict.as_of_date,
        first.contract_version,
        first.source_priority,
        as_aware_utc(first.effective_at),
    )
    for candidate in candidates.values():
        candidate_scope = (
            candidate.symbol,
            candidate.market,
            candidate.dimension,
            candidate.as_of_date,
            candidate.contract_version,
            candidate.source_priority,
            as_aware_utc(candidate.effective_at),
        )
        if candidate_scope != fact_scope:
            raise ValueError("conflict candidates do not describe the same effective fact")
    return candidates


def _lock_conflict_scope(
    session,
    current: MarketDataConflict,
) -> list[MarketDataConflict]:
    # Lock the entire logical fact scope in a stable order before re-reading
    # status/winner. Requests entering through different field-conflict IDs
    # therefore serialize on PostgreSQL instead of revoking opposite winners.
    return list(
        session.scalars(
            select(MarketDataConflict)
            .where(
                MarketDataConflict.symbol == current.symbol,
                MarketDataConflict.market == current.market,
                MarketDataConflict.dimension == current.dimension,
                MarketDataConflict.as_of_date == current.as_of_date,
            )
            .order_by(MarketDataConflict.id)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
    )


def _related_open_conflicts(
    locked_scope: list[MarketDataConflict],
    current: MarketDataConflict,
    candidate_ids: set[str],
) -> list[MarketDataConflict]:
    return [
        item
        for item in locked_scope
        if item.status == "open"
        and item.symbol == current.symbol
        and item.market == current.market
        and item.dimension == current.dimension
        and item.as_of_date == current.as_of_date
        and _conflict_candidate_ids(item) == candidate_ids
    ]


def _field_sources(raw: Any, evidence: list[dict[str, Any]]) -> dict[str, Any]:
    if isinstance(raw, Mapping) and raw:
        return dict(raw)
    if evidence:
        return {"$": [item.get("provider") for item in evidence if item.get("provider")]}
    return {}


__all__ = ["MarketDataCenterService", "MarketDataServiceError"]
