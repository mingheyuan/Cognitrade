"""Shared decisions for provider dispatch, persisted results and fund scope."""

from __future__ import annotations

from collections.abc import Mapping
from datetime import date
from typing import TYPE_CHECKING, Any

from sqlalchemy.orm import Session

from research_system.common.failures import record_runtime_failure
from research_system.market_data.contracts import (
    CoverageResult,
    DimensionCoverage,
    SnapshotStatus,
)
from research_system.market_data.historical import (
    capability_for_dimension,
    historical_provider_revision,
)
from research_system.market_data.kline_price_evidence import has_complete_price_evidence
from research_system.market_data.models import MarketDataSnapshot

if TYPE_CHECKING:
    from research_system.market_data.collection import MarketDataCollectionCoordinator
    from research_system.market_data.collection_tasks import CollectionSpec


def needs_provider(
    coordinator: MarketDataCollectionCoordinator, spec: CollectionSpec, *, mode: str, as_of_date: date
) -> bool:
    """Return false before the provider wave when a fresh slot already exists."""

    return bool(
        coordinator.dimensions_needing_collection(
            symbol=spec["symbol"],
            market=spec["market"],
            exchange_timezone=spec["exchange_timezone"],
            as_of_date=as_of_date,
            dimensions=[spec["dimension"]],
            mode=mode,
        )
    )


def profile_dependencies_pending(session: Session, coverage: CoverageResult) -> set[str]:
    """Use the same selected immutable rows as the acquisition decision.

    Without a profile revision the original reuse policy applies.
    """
    basic_item = next((row for row in coverage.dimensions if row.dimension == "0_basic"), None)
    basic = session.get(MarketDataSnapshot, basic_item.snapshot_id) if basic_item and basic_item.snapshot_id else None
    if basic is None or not basic.query_manifest_json or "company_profile_revision" not in basic.query_manifest_json:
        return set()
    from research_system.market_data.company_profile_dependencies import (
        check_company_profile_dependencies,
    )
    selected = [session.get(MarketDataSnapshot, row.snapshot_id)
                for row in coverage.dimensions if row.snapshot_id]
    check = check_company_profile_dependencies([row for row in selected if row is not None])
    return set(check["pending_dimensions"]) if check["status"] == "pending" else set()


def parse_governance_policies(payload: Mapping[str, Any] | None) -> bool:
    """Check which disclosure sources the stored governance evidence already covered."""
    from research_system.adapters.vendors.controller_pledge import POLICY

    # Current pledge coverage distinguishes no outstanding records from a failed query.
    if not payload:
        return False
    raw = payload.get("raw")
    normalized = raw if isinstance(raw, Mapping) else payload
    coverage = normalized.get("controller_pledge_coverage")
    if not coverage or coverage.get("policy") != POLICY:
        return False
    from research_system.adapters.tushare.observations import has_data
    from research_system.adapters.vendors.chairman_disclosures import (
        POLICY as CHAIRMAN_POLICY,
    )

    return has_data(normalized.get("chairman_turnover")) or normalized.get("chairman_source_policy") == CHAIRMAN_POLICY


def can_reuse_empty(
    snapshot: MarketDataSnapshot, dimension: str, historical: bool,
) -> bool:
    from research_system.market_data.native_projection import stored_native_payload

    manifest = snapshot.query_manifest_json
    # Older revisions discarded reports by date alias or used the reporting period
    # as a publication date. A zero count from those revisions needs a fresh query.
    if historical and dimension in {"6_research", "6_fund_holders"} and (
        (manifest.get("historical_provider_revision") if manifest else None) != historical_provider_revision(dimension)
    ):
        return False
    try:
        retained = stored_native_payload(snapshot)
    except ValueError as exc:
        # A broken binding cannot prove an empty result. Keep the immutable row
        # and let this explicit collection request obtain independent evidence.
        record_runtime_failure("market.verified_empty_binding", exc)
        return False
    else:
        return bool(retained)


def can_reuse_existing(
    coordinator: MarketDataCollectionCoordinator,
    coverage: DimensionCoverage,
    snapshot: MarketDataSnapshot | None,
    *,
    dimension: str,
    historical: bool,
    as_of_date: date,
    mode: str,
    dependency_pending: bool = False,
) -> bool:
    """Dispatch and persistence must agree on whether a usable report still needs acquisition."""
    if mode != "missing_or_stale" or snapshot is None or dependency_pending:
        return False
    if dimension == "11_governance" and not parse_governance_policies(snapshot.payload_json):
        return False
    capability = capability_for_dimension(dimension)
    manifest = snapshot.query_manifest_json
    value = manifest.get("collection_outcome") if manifest else None
    outcome = str(value) if value else None
    if (snapshot.status == SnapshotStatus.VERIFIED_EMPTY.value
            and (not historical or capability.can_reconstruct)
            and not can_reuse_empty(snapshot, dimension, historical)):
        return False
    if (dimension == "2_kline" and coordinator.price_evidence_collector is not None
            and not has_complete_price_evidence(snapshot, as_of_date)):
        return False
    if (
        dimension == "11_governance"
        and coverage.eligible
        and snapshot.status == SnapshotStatus.AVAILABLE.value
        and outcome == "partial"
    ):
        # Governance's usable audit partial is not a provider gap. Real
        # failed refreshes still have data_gap/retryable_failure below.
        return True
    if snapshot.status == SnapshotStatus.DATA_GAP.value and (
        not historical or capability.can_reconstruct
    ):
        # Legacy rows may lack collection_outcome. Native eligibility of
        # their nonempty envelope must not hide an acquisition gap.
        return False
    if historical and capability.can_reconstruct and outcome in {
        "partial", "retryable_failure", "unavailable",
    }:
        return False
    return bool(coverage.eligible or (coverage.degraded and not capability.can_reconstruct))
