"""Published market data queries and their API projections."""

from __future__ import annotations

from datetime import date, datetime
from typing import Any
from zoneinfo import ZoneInfo

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from research_system.common.records import parse_record, parse_values
from research_system.common.timeutil import to_iso, utc_now_iso
from research_system.market_data.bundles import BundleIntegrityError, BundleMaterializer
from research_system.market_data.company_profile_dependencies import (
    check_company_profile_dependencies,
)
from research_system.market_data.contracts import MaterializedBundle
from research_system.market_data.dimension_contracts import DimensionRegistry
from research_system.market_data.fund_collection_jobs import FUND_MARKET
from research_system.market_data.fund_holding_collection import (
    FundHoldingCollectionCoordinator,
)
from research_system.market_data.models import (
    MarketDataBundle,
    MarketDataBundleItem,
    MarketDataConflict,
    MarketDataSnapshot,
    MarketDataSnapshotEvidence,
    ReportDataManifestDependency,
    ReportDataManifestItem,
)
from research_system.market_data.repository import MarketDataRepository
from research_system.market_data.research_archive import research_publication_projection
from research_system.market_data.resolver import SnapshotResolver
from research_system.market_data.service_inputs import (
    MarketDataServiceError,
    parse_market_scope,
    parse_market_symbol,
)
from research_system.market_data.service_job_queries import CollectionJobList
from research_system.persistence.database import StrategyDatabase


def _workspace_payload(
    bundle: MarketDataBundle, materialized: MaterializedBundle
) -> dict[str, object]:
    # Legacy consumers expect all seven named sections even for a partial registry.
    names = (
        "market",
        "kline",
        "fundamental",
        "capital_flow",
        "sentiment",
        "events",
        "lhb",
    )
    sections: dict[str, dict[str, object]] = {name: {} for name in names}
    dimensions: dict[str, dict[str, object]] = {}
    for row in materialized.snapshots:
        if row["snapshot_type"] in sections:
            sections[row["snapshot_type"]] = dict(row["facts"])
        dimensions[row["dimension_id"]] = dict(row["facts"])
    return {
        "symbol": bundle.symbol,
        "name": str(sections["market"].get("name") or bundle.symbol),
        "retrieved_at": utc_now_iso(),
        "as_of_date": bundle.as_of_date.isoformat(),
        "cutoff_at": to_iso(bundle.cutoff_at),
        "quality_status": "available",
        "data_source_mode": "bundle_only",
        "bundle_id": bundle.id,
        "bundle_manifest_hash": bundle.manifest_hash,
        "contract_version": bundle.contract_version,
        "expected_dimension_count": bundle.expected_dimension_count,
        "sections": {**sections, "dimensions": dimensions},
        "snapshots": materialized.snapshots,
        "source_refs": materialized.source_refs,
    }


def _parse_evidence_rows(session: Session, snapshot_id: str) -> list[dict[str, object]]:
    evidence_rows: list[dict[str, object]] = []
    associations = list(
        session.scalars(
            select(MarketDataSnapshotEvidence).where(
                MarketDataSnapshotEvidence.snapshot_id == snapshot_id
            )
        )
    )
    repository = MarketDataRepository(session)
    for association in associations:
        evidence = repository.get_evidence(association.evidence_id)
        if evidence is None:
            continue
        evidence_rows.append(
            {
                "evidence_id": evidence.id,
                "provider": evidence.provider,
                "source_url": evidence.source_url,
                "source_kind": evidence.source_kind,
                "title": evidence.title,
                "mime_type": evidence.mime_type,
                "content_hash": evidence.content_hash,
                "content_ref": evidence.content_ref,
                "grade": evidence.grade,
                "immutable_proof": evidence.immutable_proof,
                "is_manual": evidence.is_manual,
                "published_at": to_iso(evidence.published_at),
                "observed_at": to_iso(evidence.observed_at),
                "field_paths": [association.field_path],
                "purpose": association.purpose,
                "metadata": parse_record(evidence.metadata_json),
                **research_publication_projection(evidence),
            }
        )
    return evidence_rows


class MarketDataQueries:
    """Read-only service methods using the database and registries supplied by the center."""

    database: StrategyDatabase
    registry: DimensionRegistry
    fund_registry: DimensionRegistry

    def _registry_for_market(self, market: str) -> DimensionRegistry:
        normalized = str(market or "CN_EQUITY").strip().upper()
        return self.fund_registry if normalized == FUND_MARKET else self.registry

    def get_contract(self, *, market: str = "CN_EQUITY") -> dict[str, Any]:
        registry = self._registry_for_market(market)
        payload = registry.contract_payload()
        payload["dimensions"] = [
            {**item, "id": item["dimension"], "order": item["ordinal"]}
            for item in payload["dimensions"]
        ]
        payload["server_time"] = utc_now_iso()
        payload["collector_count"] = registry.expected_dimension_count
        payload["asset_family"] = "fund" if registry is self.fund_registry else "equity"
        payload["market"] = str(market or "CN_EQUITY").strip().upper()
        payload["derived_report_dimensions"] = (
            [] if registry is self.fund_registry else ["20", "21", "22"]
        )
        return payload

    def get_coverage(
        self,
        *,
        symbol: str,
        market: str,
        as_of_date: date,
        cutoff_at: datetime | None = None,
    ) -> dict[str, Any]:
        symbol = parse_market_symbol(symbol)
        resolved_market, exchange_timezone = parse_market_scope(symbol, market)
        registry = self._registry_for_market(resolved_market)
        with self.database.session() as session:
            repository = MarketDataRepository(session)
            coverage = SnapshotResolver(repository, registry=registry).coverage(
                symbol,
                resolved_market,
                as_of_date,
                cutoff_at,
                exchange_timezone=exchange_timezone,
            )
            latest = repository.latest_bundle(
                symbol=symbol,
                market=resolved_market,
                as_of_date=as_of_date,
                contract_version=registry.contract_version,
            )
            result = coverage.model_dump(mode="json")
            if resolved_market != FUND_MARKET:
                result["company_profile_dependencies"] = (
                    check_company_profile_dependencies(
                        [
                            repository.require_snapshot(item.snapshot_id)
                            for item in coverage.dimensions
                            if item.snapshot_id
                        ]
                    )
                )
            result["counts"] = {
                "available": coverage.available_count,
                "verified_empty": coverage.verified_empty_count,
                "data_gap": coverage.gap_count,
                "conflict": coverage.conflict_count,
                "stale": coverage.stale_count,
                "degraded": coverage.degraded_dimension_count,
            }
            result["dimensions"] = [
                {
                    **row,
                    "dimension_id": row["dimension"],
                    "freshness_status": (
                        "stale"
                        if row["stale"]
                        else "fresh"
                        if row["snapshot_id"]
                        else "unknown"
                    ),
                }
                for row in result["dimensions"]
            ]
            result["latest_bundle"] = (
                self._bundle_payload(session, latest, include_items=False)
                if latest is not None
                else None
            )
            return result

    def list_snapshots(
        self,
        *,
        symbol: str | None = None,
        dimension_id: str | None = None,
        as_of_date: date | None = None,
        limit: int = 50,
        offset: int = 0,
    ) -> dict[str, Any]:
        page_limit = max(1, min(int(limit), 200))
        page_offset = max(0, int(offset))
        with self.database.session() as session:
            filters = []
            if symbol:
                filters.append(MarketDataSnapshot.symbol == parse_market_symbol(symbol))
            if dimension_id:
                filters.append(MarketDataSnapshot.dimension == dimension_id)
            if as_of_date:
                filters.append(MarketDataSnapshot.as_of_date == as_of_date)
            total = int(
                session.execute(
                    select(func.count()).select_from(MarketDataSnapshot).where(*filters)
                ).scalar_one()
            )
            rows = list(
                session.scalars(
                    select(MarketDataSnapshot)
                    .where(*filters)
                    .order_by(
                        MarketDataSnapshot.published_at.desc(),
                        MarketDataSnapshot.created_at.desc(),
                    )
                    .offset(page_offset)
                    .limit(page_limit)
                )
            )
            return {
                "items": [
                    self._snapshot_payload(session, row, detailed=False) for row in rows
                ],
                "total_count": total,
                "limit": page_limit,
                "offset": page_offset,
            }

    def get_snapshot(self, snapshot_id: str) -> dict[str, Any]:
        with self.database.session() as session:
            row = session.get(MarketDataSnapshot, snapshot_id)
            if row is None:
                raise MarketDataServiceError(
                    "market_data_snapshot_not_found", "未找到行情快照", status_code=404
                )
            return self._snapshot_payload(session, row, detailed=True)

    def get_workspace_market_data(
        self,
        *,
        symbol: str,
        as_of_date: date | None = None,
        market: str = "",
    ) -> dict[str, Any]:
        """Read the latest immutable Bundle for the legacy finance workspace.

        This compatibility projection is intentionally DB-only. ``GET`` callers
        cannot request a refresh; acquisition belongs to collection jobs.
        """

        symbol = parse_market_symbol(symbol)
        resolved_market, exchange_timezone = parse_market_scope(symbol, market)
        target_date = as_of_date or datetime.now(ZoneInfo(exchange_timezone)).date()
        with self.database.session() as session:
            repository = MarketDataRepository(session)
            bundle = repository.latest_bundle(
                symbol=symbol,
                market=resolved_market,
                as_of_date=target_date,
                contract_version=self.registry.contract_version,
            )
            if bundle is None:
                raise MarketDataServiceError(
                    "published_bundle_missing",
                    f"{symbol} 在 {target_date.isoformat()} 没有已发布 Bundle；请先显式采集并发布",
                    status_code=404,
                )
            try:
                materialized = BundleMaterializer(
                    repository, registry=self.registry
                ).materialize(bundle.id)
            except BundleIntegrityError as exc:
                raise MarketDataServiceError(
                    "published_bundle_invalid",
                    "已发布 Bundle 未通过完整性校验",
                    status_code=409,
                ) from exc
            return _workspace_payload(bundle, materialized)

    def list_collection_jobs(self, **kwargs: Any) -> dict[str, Any]:
        query = CollectionJobList.from_request(kwargs)
        with self.database.session() as session:
            return query.read(
                session,
                self.registry,
                FundHoldingCollectionCoordinator.project_profile_dependency_gaps,
            )

    def list_bundles(
        self,
        *,
        symbol: str | None = None,
        as_of_date: date | None = None,
        limit: int = 50,
        offset: int = 0,
    ) -> dict[str, Any]:
        page_limit = max(1, min(int(limit), 200))
        page_offset = max(0, int(offset))
        with self.database.session() as session:
            filters = []
            if symbol:
                filters.append(MarketDataBundle.symbol == parse_market_symbol(symbol))
            if as_of_date:
                filters.append(MarketDataBundle.as_of_date == as_of_date)
            total = int(
                session.execute(
                    select(func.count()).select_from(MarketDataBundle).where(*filters)
                ).scalar_one()
            )
            rows = list(
                session.scalars(
                    select(MarketDataBundle)
                    .where(*filters)
                    .order_by(
                        MarketDataBundle.as_of_date.desc(),
                        MarketDataBundle.revision.desc(),
                    )
                    .offset(page_offset)
                    .limit(page_limit)
                )
            )
            return {
                "items": [
                    self._bundle_payload(session, row, include_items=False)
                    for row in rows
                ],
                "total_count": total,
                "limit": page_limit,
                "offset": page_offset,
            }

    def get_bundle(self, bundle_id: str) -> dict[str, Any]:
        with self.database.session() as session:
            row = session.get(MarketDataBundle, bundle_id)
            if row is None:
                raise MarketDataServiceError(
                    "market_data_bundle_not_found", "未找到数据 Bundle", status_code=404
                )
            payload = self._bundle_payload(session, row, include_items=True)
            if row.status == "published" and row.invalidated_at is None:
                try:
                    materialized = BundleMaterializer(
                        MarketDataRepository(session),
                        registry=self._registry_for_market(row.market),
                    ).materialize(row.id)
                    payload["materialized_snapshot_count"] = len(materialized.snapshots)
                    payload["integrity_verified"] = True
                except BundleIntegrityError as exc:
                    payload["integrity_verified"] = False
                    payload["integrity_error"] = str(exc)
            return payload

    def _snapshot_payload(
        self, session: Session, row: MarketDataSnapshot, *, detailed: bool
    ) -> dict[str, object]:
        evidence_rows: list[dict[str, object]] = []
        conflicts = []
        if detailed:
            evidence_rows = _parse_evidence_rows(session, row.id)
            conflict_rows = list(
                session.scalars(
                    select(MarketDataConflict)
                    .where(
                        MarketDataConflict.symbol == row.symbol,
                        MarketDataConflict.market == row.market,
                        MarketDataConflict.dimension == row.dimension,
                        MarketDataConflict.as_of_date == row.as_of_date,
                    )
                    .order_by(MarketDataConflict.created_at)
                )
            )
            conflicts = [self._conflict_payload(item) for item in conflict_rows]
        payload: dict[str, object] = {
            "id": row.id,
            "snapshot_id": row.id,
            "symbol": row.symbol,
            "market": row.market,
            "dimension": row.dimension,
            "dimension_id": row.dimension,
            "as_of_date": row.as_of_date.isoformat(),
            "status": "revoked" if row.revoked_at is not None else row.status,
            "evidence_grade": row.evidence_grade,
            "content_hash": row.content_hash,
            "effective_at": to_iso(row.effective_at),
            "published_at": to_iso(row.published_at),
            "observed_at": to_iso(row.observed_at),
            "ingested_at": to_iso(row.ingested_at),
            "revoked_at": to_iso(row.revoked_at),
            "revoke_reason": row.revoke_reason,
            "superseded_by_id": row.superseded_by_id,
            "origin": row.origin,
            "source_provider": evidence_rows[0]["provider"] if evidence_rows else None,
        }
        if detailed:
            payload.update(
                {
                    "contract_version": row.contract_version,
                    "payload": parse_record(row.payload_json),
                    "validation": parse_record(row.validation_json),
                    "query_manifest": parse_record(row.query_manifest_json),
                    "field_provenance": parse_record(row.field_sources_json),
                    "evidence": evidence_rows,
                    "conflicts": conflicts,
                }
            )
        return payload

    def _bundle_payload(
        self, session: Session, row: MarketDataBundle, *, include_items: bool
    ) -> dict[str, object]:
        report_references = int(
            session.execute(
                select(func.count())
                .select_from(ReportDataManifestItem)
                .where(ReportDataManifestItem.bundle_id == row.id)
            ).scalar_one()
        )
        report_references += int(
            session.execute(
                select(func.count())
                .select_from(ReportDataManifestDependency)
                .where(ReportDataManifestDependency.bundle_id == row.id)
            ).scalar_one()
        )
        payload: dict[str, object] = {
            "id": row.id,
            "bundle_id": row.id,
            "symbol": row.symbol,
            "market": row.market,
            "exchange_timezone": row.exchange_timezone,
            "as_of_date": row.as_of_date.isoformat(),
            "cutoff_at": to_iso(row.cutoff_at),
            "contract_version": row.contract_version,
            "status": row.status,
            "revision": row.revision,
            "expected_dimension_count": row.expected_dimension_count,
            "ready_dimension_count": row.ready_dimension_count,
            "available_count": row.available_count,
            "verified_empty_count": row.verified_empty_count,
            "manifest_hash": row.manifest_hash,
            "supersedes_bundle_id": row.supersedes_bundle_id,
            "published_at": to_iso(row.published_at),
            "invalidated_at": to_iso(row.invalidated_at),
            "invalidation_reason": row.invalidation_reason,
            "report_reference_count": report_references,
            **parse_record(row.coverage_json),
        }
        if include_items:
            items = list(
                session.scalars(
                    select(MarketDataBundleItem)
                    .where(MarketDataBundleItem.bundle_id == row.id)
                    .order_by(MarketDataBundleItem.ordinal)
                )
            )
            payload["items"] = [
                {
                    "dimension": item.dimension,
                    "dimension_id": item.dimension,
                    "ordinal": item.ordinal,
                    "snapshot_id": item.snapshot_id,
                    "content_hash": item.snapshot_content_hash,
                    "status": item.snapshot_status,
                    "evidence_grade": item.evidence_grade,
                }
                for item in items
            ]
        return payload

    @staticmethod
    def _conflict_payload(row: MarketDataConflict) -> dict[str, object]:
        resolution = parse_record(row.resolution_json)
        return {
            "id": row.id,
            "conflict_id": row.id,
            "snapshot_id": row.snapshot_id,
            "symbol": row.symbol,
            "market": row.market,
            "dimension_id": row.dimension,
            "as_of_date": row.as_of_date.isoformat(),
            "cutoff_at": to_iso(row.cutoff_at),
            "field_path": row.field_path,
            "status": row.status,
            "candidates": parse_values(row.candidate_values_json),
            "candidate_evidence": parse_values(row.candidate_evidence_json),
            "resolution": resolution,
            "resolved_candidate_id": resolution.get("selected_snapshot_id"),
            "resolution_reason": resolution.get("reason"),
            "resolved_by": row.resolved_by,
            "resolved_at": to_iso(row.resolved_at),
        }
