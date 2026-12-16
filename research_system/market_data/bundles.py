from __future__ import annotations

from collections.abc import Iterable, Mapping, Sequence
from copy import deepcopy
from dataclasses import dataclass
from datetime import UTC, date, datetime
from typing import Any, Protocol, TypedDict

from research_system.common.records import parse_record, parse_values
from research_system.common.timeutil import as_aware_utc
from research_system.market_data.company_profile_dependencies import (
    check_company_profile_dependencies,
)
from research_system.market_data.contracts import (
    BundleStatus,
    CoverageResult,
    EvidenceGrade,
    EvidenceInput,
    MaterializedBundle,
    SnapshotStatus,
    canonical_hash,
    canonical_json,
    cutoff_at_for_date,
    is_supported_uzi_contract_version,
    require_aware_utc,
)
from research_system.market_data.dimension_contracts import (
    DEFAULT_DIMENSION_REGISTRY,
    DimensionContract,
    DimensionRegistry,
    registry_for_contract_version,
)
from research_system.market_data.evidence_bindings import load_bound_evidence
from research_system.market_data.historical import is_safe_degradation_manifest
from research_system.market_data.ingestion import (
    observe_snapshot,
    snapshot_content_hash,
    validate_persisted_snapshot_contract,
)
from research_system.market_data.models import (
    MarketDataBundle,
    MarketDataBundleItem,
    MarketDataEvidence,
    MarketDataSeriesPoint,
    MarketDataSnapshot,
)
from research_system.market_data.native_projection import (
    PROJECTION_VERSION,
    V2_PROJECTION_VERSION,
    V3_PROJECTION_VERSION,
    V4_PROJECTION_VERSION,
    V5_PROJECTION_VERSION,
    V6_PROJECTION_VERSION,
    V7_PROJECTION_VERSION,
    project_native_result,
    stored_native_payload,
)
from research_system.market_data.repository import MarketDataRepository
from research_system.market_data.resolver import (
    SnapshotResolver,
    snapshot_pit_visibility_errors,
)
from research_system.market_data.uzi_gate import native_payload, native_quality


class BundlePublicationError(RuntimeError):
    pass


def _parse_issue_records(coverage: CoverageResult) -> list[Mapping[str, Any]]:
    records = parse_values(coverage.uzi_integrity.get("issues"))
    return [issue for issue in records if isinstance(issue, dict)]


class IncompleteBundleError(BundlePublicationError):
    def __init__(self, coverage: CoverageResult) -> None:
        self.coverage = coverage
        self.missing_dimensions = [
            item.dimension for item in coverage.dimensions if item.snapshot_id is None
        ]
        self.blocked_dimensions = [
            item.dimension
            for item in coverage.dimensions
            if item.snapshot_id is not None and not item.eligible
        ]
        for issue in _parse_issue_records(coverage):
            if issue.get("severity") != "critical":
                continue
            dimension = str(issue.get("dimension") or "").strip()
            if dimension and dimension != "overall" and dimension not in self.blocked_dimensions:
                self.blocked_dimensions.append(dimension)
        details = [
            f"{item.dimension}: {item.reason or 'not ready'}"
            for item in coverage.dimensions
            if not item.eligible
        ]
        super().__init__("cannot publish an incomplete UZI day bundle; " + "; ".join(details))


class BundleIntegrityError(RuntimeError):
    pass


class CompanyProfileDependencyError(BundleIntegrityError):
    """Independent fixed-input consistency failure, not a native critical."""

    def __init__(self, state: dict[str, Any]) -> None:
        self.company_profile_dependencies = state
        details = "; ".join(f"{row['dimension']}: {row['reason']}" for row in state["issues"])
        super().__init__(f"company profile dependencies {state['status']}; {details}")


def require_company_profile_dependencies(
    selected_snapshots: Mapping[str, MarketDataSnapshot] | Iterable[MarketDataSnapshot],
) -> None:
    state = check_company_profile_dependencies(selected_snapshots)
    if not state["can_freeze"]:
        raise CompanyProfileDependencyError(state)


_BONUS_VERSIONS = {V5_PROJECTION_VERSION, V6_PROJECTION_VERSION, V7_PROJECTION_VERSION, PROJECTION_VERSION}
_TRANSPORT_VERSIONS = {V3_PROJECTION_VERSION, V4_PROJECTION_VERSION, *_BONUS_VERSIONS}
_DOCUMENT_VERSIONS = {V2_PROJECTION_VERSION, *_TRANSPORT_VERSIONS}


class _TransportSnapshot(Protocol):
    @property
    def query_manifest_json(self) -> Mapping[str, Any]: ...

    @property
    def payload_json(self) -> Mapping[str, Any]: ...


def _parse_transport_metadata(row: object) -> object:
    if isinstance(row, MarketDataEvidence):
        metadata: object = row.metadata_json
    elif isinstance(row, EvidenceInput):
        metadata = row.metadata
    else:
        # External evidence projections can expose either storage field.
        metadata = getattr(row, "metadata_json", None)
        if not isinstance(metadata, dict):
            metadata = getattr(row, "metadata", {})
    return metadata


def _parse_transport_marker(manifest: Mapping[str, Any] | None) -> Mapping[str, Any]:
    marker: Mapping[str, Any] = (manifest or {}).get("native_symbol_transport") or {}
    return marker


def native_transport_facts(
    snapshot: _TransportSnapshot, *, evidence: Iterable[MarketDataEvidence | EvidenceInput],
    cutoff_at: datetime, projection_version: str = PROJECTION_VERSION,
) -> dict[str, object]:
    """Expose native roots, and only bonus observations fixed before cutoff.

    No default None/[] is manufactured for old snapshots or late historical
    reconstruction. The immutable transport proof can follow a later fact
    revision without pretending the revision itself was observed in the past.
    """
    if projection_version not in _TRANSPORT_VERSIONS:
        return {}
    result: dict[str, object] = (
        {"_uzi_bonus_projection": projection_version} if projection_version in _BONUS_VERSIONS else {}
    )
    payload = stored_native_payload(snapshot, version=projection_version)
    marker = _parse_transport_marker(snapshot.query_manifest_json)
    if marker.get("version") != "native-symbol-transport-v1":
        return result
    transport = {key: deepcopy(payload[key]) for key in ("_uzi_root_fields", "_uzi_top_level_fields") if isinstance(payload.get(key), dict)}
    digest = canonical_hash(transport)
    if digest != marker.get("content_hash"):
        raise BundleIntegrityError("native symbol transport hash mismatch")
    result.update({key: value for key, value in transport.items() if key == "_uzi_root_fields"})
    proof = False
    for row in evidence:
        metadata = _parse_transport_metadata(row)
        if (
            row.source_kind == "native_symbol_transport"
            and isinstance(metadata, dict)
            and metadata.get("transport_version") == "native-symbol-transport-v1"
            and row.content_hash == digest
            # Older proofs duplicated the full JSON. New hash-only proofs
            # bind the same immutable payload and actual observation time.
            and (
                row.inline_content is None and metadata.get("content_storage") == "immutable_snapshot_payload"
                or row.inline_content == canonical_json(transport)
            )
            and row.grade in {EvidenceGrade.A.value, EvidenceGrade.B.value}
            and not row.is_manual and row.immutable_proof
            and as_aware_utc(row.observed_at) <= cutoff_at
            and as_aware_utc(row.published_at) <= cutoff_at
        ):
            proof = True
            break
    if proof and "_uzi_top_level_fields" in transport:
        result["_uzi_top_level_fields"] = transport["_uzi_top_level_fields"]
    elif "_uzi_top_level_fields" in transport:
        result["_uzi_transport_limitations"] = {
            "bonus_status": "not_fixed_historical",
            "reason": "no_bound_pre_cutoff_symbol_transport_observation",
        }
    return result


class _ManifestItem(TypedDict):
    dimension: str
    ordinal: int
    snapshot_id: str | None
    content_hash: str | None
    status: str | None
    evidence_grade: str | None


@dataclass(frozen=True)
class _PublicationPlan:
    symbol: str
    market: str
    as_of_date: date
    exchange_timezone: str
    cutoff_at: datetime
    publication_time: datetime
    coverage: CoverageResult
    items: list[_ManifestItem]
    manifest_hash: str


def _manifest_payload(
    *,
    symbol: str,
    market: str,
    as_of_date: date,
    cutoff_at: datetime,
    contract_version: str,
    items: Sequence[Mapping[str, Any]],
) -> dict[str, object]:
    return {
        "symbol": symbol,
        "market": market,
        "as_of_date": as_of_date,
        "cutoff_at": cutoff_at,
        "contract_version": contract_version,
        "items": [
            {
                "dimension": item["dimension"],
                "ordinal": item["ordinal"],
                "snapshot_id": item["snapshot_id"],
                "content_hash": item["content_hash"],
                "status": item["status"],
                "evidence_grade": item["evidence_grade"],
            }
            for item in sorted(items, key=lambda row: int(row["ordinal"]))
        ],
    }


def bundle_manifest_hash(**kwargs: Any) -> str:
    return canonical_hash(_manifest_payload(**kwargs))


def _parse_integrity_issues(coverage: CoverageResult) -> list[dict[str, str]]:
    return [
        {
            "severity": str(issue.get("severity") or "warning"),
            "check": str(issue.get("check") or ""),
            "dimension": str(issue.get("dimension") or "overall"),
            "message": str(issue.get("message") or "")[:500],
        }
        for issue in _parse_issue_records(coverage)
    ]


class BundlePublisher:
    def __init__(
        self,
        repository: MarketDataRepository,
        *,
        registry: DimensionRegistry = DEFAULT_DIMENSION_REGISTRY,
        resolver: SnapshotResolver | None = None,
    ) -> None:
        self.repository = repository
        self.registry = registry
        self.resolver = resolver or SnapshotResolver(repository, registry=registry)

    def publish(
        self,
        *,
        symbol: str,
        market: str,
        as_of_date: date,
        cutoff_at: datetime | None = None,
        exchange_timezone: str = "Asia/Shanghai",
        published_by: str = "system",
        now: datetime | None = None,
        allow_degraded: bool = False,
        expected_manifest_hash: str | None = None,
    ) -> MarketDataBundle:
        # Bundle revisions and Snapshot revocation share this transaction lock.
        # It closes both the max(revision)+1 race and the gap between resolving
        # a candidate and persisting its immutable item rows.
        normalized_symbol = symbol.strip().upper()
        normalized_market = market.strip().upper()
        self.repository.lock_snapshot_scope_for_publication(
            symbol=normalized_symbol,
            market=normalized_market,
            as_of_date=as_of_date,
            contract_version=self.registry.contract_version,
        )
        plan = self._publication_plan(
            symbol=normalized_symbol,
            market=normalized_market,
            as_of_date=as_of_date,
            cutoff_at=cutoff_at,
            exchange_timezone=exchange_timezone,
            now=now,
            allow_degraded=allow_degraded,
        )
        self._lock_candidates(plan)
        if (
            expected_manifest_hash is not None
            and plan.manifest_hash != expected_manifest_hash
        ):
            raise BundleIntegrityError(
                "publication candidate changed before confirmation; refresh the proposal"
            )

        existing = self.repository.find_bundle_by_hash(plan.manifest_hash)
        if existing is not None:
            if existing.invalidated_at is not None:
                raise BundleIntegrityError(
                    "the identical manifest was previously invalidated; acquire corrected snapshots"
                )
            return existing

        return self._persist_publication(plan, published_by)

    def _lock_candidates(self, plan: _PublicationPlan) -> None:
        locked_snapshots = {
            snapshot.id: snapshot
            for snapshot in self.repository.lock_snapshots_for_update(
                row["snapshot_id"] for row in plan.items if row["snapshot_id"]
            )
        }
        for row in plan.items:
            snapshot_id = row["snapshot_id"]
            if snapshot_id is None:
                continue
            snapshot = locked_snapshots.get(snapshot_id)
            if snapshot is None:
                raise BundleIntegrityError(
                    f"publication candidate Snapshot disappeared: {snapshot_id}"
                )
            if snapshot.revoked_at is not None:
                raise BundleIntegrityError(
                    f"publication candidate Snapshot was revoked: {snapshot_id}"
                )
            if (
                snapshot.symbol != plan.symbol
                or snapshot.market != plan.market
                or snapshot.as_of_date != plan.as_of_date
                or snapshot.contract_version != self.registry.contract_version
                or snapshot.dimension != row["dimension"]
                or snapshot.content_hash != row["content_hash"]
                or snapshot.status != row["status"]
            ):
                raise BundleIntegrityError(
                    f"publication candidate Snapshot changed before persistence: {snapshot_id}"
                )

    def _persist_publication(
        self, plan: _PublicationPlan, published_by: str
    ) -> MarketDataBundle:
        coverage = plan.coverage
        previous = self.repository.latest_bundle(
            symbol=plan.symbol,
            market=plan.market,
            as_of_date=plan.as_of_date,
            contract_version=self.registry.contract_version,
        )
        bundle = self.repository.add_bundle(
            MarketDataBundle(
                symbol=plan.symbol,
                market=plan.market,
                exchange_timezone=plan.exchange_timezone,
                as_of_date=plan.as_of_date,
                cutoff_at=plan.cutoff_at,
                contract_version=self.registry.contract_version,
                status=BundleStatus.PUBLISHED.value,
                revision=self.repository.next_bundle_revision(
                    symbol=plan.symbol,
                    market=plan.market,
                    as_of_date=plan.as_of_date,
                    contract_version=self.registry.contract_version,
                ),
                expected_dimension_count=coverage.expected_dimension_count,
                ready_dimension_count=coverage.ready_dimension_count,
                available_count=coverage.available_count,
                verified_empty_count=coverage.verified_empty_count,
                coverage_json=coverage.model_dump(mode="json"),
                manifest_hash=plan.manifest_hash,
                supersedes_bundle_id=previous.id if previous else None,
                published_by=published_by,
                published_at=plan.publication_time,
            )
        )
        for row in plan.items:
            self.repository.add_bundle_item(
                MarketDataBundleItem(
                    bundle_id=bundle.id,
                    dimension=row["dimension"],
                    ordinal=row["ordinal"],
                    snapshot_id=row["snapshot_id"],
                    snapshot_content_hash=row["content_hash"],
                    snapshot_status=row["status"],
                    evidence_grade=row["evidence_grade"],
                )
            )
        return bundle

    def propose(
        self,
        *,
        symbol: str,
        market: str,
        as_of_date: date,
        cutoff_at: datetime | None = None,
        exchange_timezone: str = "Asia/Shanghai",
        now: datetime | None = None,
        allow_degraded: bool = False,
    ) -> dict[str, Any]:
        """Return the exact immutable manifest that ``publish`` would create."""

        plan = self._publication_plan(
            symbol=symbol.strip().upper(),
            market=market.strip().upper(),
            as_of_date=as_of_date,
            cutoff_at=cutoff_at,
            exchange_timezone=exchange_timezone,
            now=now,
            allow_degraded=allow_degraded,
        )
        coverage = plan.coverage
        degraded_dimensions = [
            {
                "dimension": item.dimension,
                "status": item.status.value if item.status else None,
                "reason": item.reason,
            }
            for item in coverage.dimensions
            if item.snapshot_id is None or not item.eligible
        ]
        uzi_issues = _parse_integrity_issues(coverage)
        missing_dimensions = sorted(
            {
                str(item["dimension"])
                for item in degraded_dimensions
                if item["dimension"]
            }
            | {issue["dimension"] for issue in uzi_issues if issue["dimension"]}
        )
        return {
            "symbol": plan.symbol,
            "market": plan.market,
            "exchange_timezone": coverage.exchange_timezone,
            "as_of_date": as_of_date.isoformat(),
            "cutoff_at": plan.cutoff_at.isoformat(),
            "contract_version": self.registry.contract_version,
            "manifest_hash": plan.manifest_hash,
            "expected_dimension_count": coverage.expected_dimension_count,
            "ready_dimension_count": coverage.ready_dimension_count,
            "resolved_dimension_count": coverage.resolved_dimension_count,
            "report_ready": coverage.report_ready,
            "report_generatable": coverage.report_generatable,
            "quality": coverage.quality,
            "gate_policy": coverage.gate_policy,
            "degraded": not coverage.report_ready,
            "missing_dimensions": missing_dimensions,
            "degraded_dimensions": degraded_dimensions,
            "uzi_issues": uzi_issues,
            "uzi_critical_count": int(
                coverage.uzi_integrity.get("critical_count") or 0
            ),
            "uzi_warning_count": int(coverage.uzi_integrity.get("warning_count") or 0),
            "items": [dict(item) for item in plan.items],
        }

    def _publication_plan(
        self,
        *,
        symbol: str,
        market: str,
        as_of_date: date,
        cutoff_at: datetime | None,
        exchange_timezone: str,
        now: datetime | None,
        allow_degraded: bool,
    ) -> _PublicationPlan:
        cutoff = (
            require_aware_utc(cutoff_at, field_name="cutoff_at")
            if cutoff_at is not None
            else cutoff_at_for_date(as_of_date, exchange_timezone)
        )
        publication_time = require_aware_utc(now or datetime.now(UTC), field_name="now")
        coverage = self.resolver.coverage(
            symbol,
            market,
            as_of_date,
            cutoff,
            exchange_timezone=exchange_timezone,
            now=publication_time,
        )
        self._verify_selected_snapshots(coverage, cutoff)
        uses_uzi_gate = is_supported_uzi_contract_version(
            self.registry.contract_version
        )
        if not coverage.report_ready and not (
            coverage.report_generatable and (uses_uzi_gate or allow_degraded)
        ):
            raise IncompleteBundleError(coverage)

        rows: list[_ManifestItem] = [
            {
                "dimension": item.dimension,
                "ordinal": item.ordinal,
                "snapshot_id": item.snapshot_id,
                "content_hash": item.content_hash,
                "status": item.status.value if item.status else None,
                "evidence_grade": item.evidence_grade.value
                if item.evidence_grade
                else None,
            }
            for item in coverage.dimensions
        ]
        manifest_hash = bundle_manifest_hash(
            symbol=symbol,
            market=market,
            as_of_date=as_of_date,
            cutoff_at=cutoff,
            contract_version=self.registry.contract_version,
            items=rows,
        )
        return _PublicationPlan(
            symbol=symbol,
            market=market,
            as_of_date=as_of_date,
            exchange_timezone=exchange_timezone,
            cutoff_at=cutoff,
            publication_time=publication_time,
            coverage=coverage,
            items=rows,
            manifest_hash=manifest_hash,
        )

    def _verify_selected_snapshots(
        self, coverage: CoverageResult, cutoff: datetime
    ) -> None:
        pit_errors: list[str] = []
        selected_snapshots = []
        for item in coverage.dimensions:
            if item.snapshot_id is None:
                continue
            snapshot = self.repository.require_snapshot(item.snapshot_id)
            selected_snapshots.append(snapshot)
            pit_errors.extend(
                f"{item.dimension}: {error}"
                for error in snapshot_pit_visibility_errors(
                    self.repository,
                    snapshot,
                    cutoff,
                )
            )
        if pit_errors:
            raise BundleIntegrityError(
                "publication candidate crosses the PIT cutoff; "
                + "; ".join(dict.fromkeys(pit_errors))
            )
        require_company_profile_dependencies(selected_snapshots)


@dataclass(frozen=True)
class _BundleRead:
    bundle: MarketDataBundle
    registry: DimensionRegistry
    projection_version: str
    uses_uzi_gate: bool
    degraded: bool


@dataclass(frozen=True)
class _StoredSlot:
    snapshot: MarketDataSnapshot
    series: list[MarketDataSeriesPoint]
    evidence: list[MarketDataEvidence]
    payload: dict[str, object]
    manifest: Mapping[str, Any]
    strict: bool


class _ProjectedSnapshot(TypedDict):
    snapshot_type: str
    dimension: str
    dimension_id: str
    snapshot_id: str
    symbol: str
    query: str
    snapshot_date: str
    facts: dict[str, object]
    availability_status: str
    quality_status: str
    evidence_grade: str
    content_hash: str
    contract_version: str
    effective_at: str
    published_at: str
    observed_at: str
    field_sources: dict[str, object]
    query_manifest: dict[str, object]
    source_refs: list[dict[str, object]]
    source: dict[str, object]


def _verify_snapshot_identity(
    bundle: MarketDataBundle,
    item: MarketDataBundleItem,
    snapshot: MarketDataSnapshot,
) -> None:
    if snapshot.symbol != bundle.symbol:
        raise BundleIntegrityError(
            f"bundle item {item.dimension} points at another symbol"
        )
    if snapshot.market != bundle.market:
        raise BundleIntegrityError(
            f"bundle item {item.dimension} points at another market"
        )
    if snapshot.as_of_date != bundle.as_of_date:
        raise BundleIntegrityError(
            f"bundle item {item.dimension} points at another as-of date"
        )
    if snapshot.exchange_timezone != bundle.exchange_timezone:
        raise BundleIntegrityError(
            f"bundle item {item.dimension} uses another exchange timezone"
        )
    if snapshot.dimension != item.dimension:
        raise BundleIntegrityError(
            f"bundle item {item.dimension} points at another dimension"
        )
    if snapshot.contract_version != bundle.contract_version:
        raise BundleIntegrityError(
            f"snapshot {snapshot.id} has a different contract version"
        )
    if snapshot.content_hash != item.snapshot_content_hash:
        raise BundleIntegrityError(f"snapshot hash drift detected for {item.dimension}")


def _parse_stored_slot(
    context: _BundleRead,
    item: MarketDataBundleItem,
    snapshot: MarketDataSnapshot,
    evidence: list[MarketDataEvidence],
    series: list[MarketDataSeriesPoint],
) -> _StoredSlot:
    payload = parse_record(snapshot.payload_json)
    manifest = parse_record(snapshot.query_manifest_json)
    calculated_snapshot_hash = snapshot_content_hash(
        symbol=snapshot.symbol,
        market=snapshot.market,
        exchange_timezone=snapshot.exchange_timezone,
        dimension=snapshot.dimension,
        contract_version=snapshot.contract_version,
        as_of_date=snapshot.as_of_date,
        status=snapshot.status,
        evidence_grade=snapshot.evidence_grade,
        payload=payload,
        effective_at=as_aware_utc(snapshot.effective_at),
        published_at=as_aware_utc(snapshot.published_at),
        source_version=snapshot.source_version,
        source_priority=snapshot.source_priority,
        query_manifest=manifest,
        field_sources=parse_record(snapshot.field_sources_json),
        series_hashes=[point.content_hash for point in series],
    )
    if calculated_snapshot_hash != snapshot.content_hash:
        raise BundleIntegrityError(
            f"snapshot payload hash verification failed for {item.dimension}"
        )
    safe_degradation = (
        context.degraded
        and snapshot.status == SnapshotStatus.DATA_GAP.value
        and is_safe_degradation_manifest(snapshot.query_manifest_json)
    )
    return _StoredSlot(
        snapshot,
        series,
        evidence,
        payload,
        manifest,
        not context.uses_uzi_gate and not safe_degradation,
    )


def _verify_slot_status(
    context: _BundleRead,
    contract: DimensionContract,
    item: MarketDataBundleItem,
    slot: _StoredSlot,
) -> None:
    snapshot = slot.snapshot
    if slot.strict:
        contract_errors = validate_persisted_snapshot_contract(
            snapshot,
            contract=contract,
            expected_contract_version=context.registry.contract_version,
        )
        if contract_errors:
            raise BundleIntegrityError(
                f"snapshot {snapshot.id} failed contract validation: "
                + "; ".join(contract_errors)
            )
    if snapshot.status != item.snapshot_status or (
        slot.strict
        and snapshot.status
        not in {
            SnapshotStatus.AVAILABLE.value,
            SnapshotStatus.VERIFIED_EMPTY.value,
        }
    ):
        raise BundleIntegrityError(
            f"snapshot status drift detected for {item.dimension}"
        )
    if slot.strict and (
        snapshot.evidence_grade != item.evidence_grade
        or snapshot.evidence_grade
        not in {
            EvidenceGrade.A.value,
            EvidenceGrade.B.value,
        }
    ):
        raise BundleIntegrityError(
            f"snapshot evidence grade is invalid for {item.dimension}"
        )
    if snapshot.revoked_at is not None:
        raise BundleIntegrityError(f"snapshot {snapshot.id} was revoked")


def _verify_fund_slot(slot: _StoredSlot, registry: DimensionRegistry) -> None:
    from research_system.market_data.fund_holdings_contracts import (
        FUND_HOLDINGS_CONTRACT_VERSION,
        FundHoldingsSemanticError,
        validate_persisted_fund_top_holdings,
    )

    if registry.contract_version == FUND_HOLDINGS_CONTRACT_VERSION:
        try:
            validate_persisted_fund_top_holdings(slot.snapshot, evidence=slot.evidence)
        except FundHoldingsSemanticError as exc:
            raise BundleIntegrityError(
                f"snapshot {slot.snapshot.id} failed fund holdings semantic validation: "
                + "; ".join(exc.errors)
            ) from exc


def _parse_text_bindings(slot: _StoredSlot) -> dict[str, dict[str, object]]:
    archive = slot.manifest.get("research_archive", {})
    text_bindings = archive.get("text_extractions", [])
    if not isinstance(text_bindings, list) or any(
        not isinstance(binding, dict)
        or not isinstance(binding.get("evidence_key"), str)
        or not isinstance(binding.get("binding"), dict)
        for binding in text_bindings
    ):
        raise BundleIntegrityError("research text binding set is invalid")
    expected_text = {
        binding["evidence_key"]: binding["binding"] for binding in text_bindings
    }
    if len(expected_text) != len(text_bindings) or not set(expected_text).issubset(
        {proof.evidence_key for proof in slot.evidence}
    ):
        raise BundleIntegrityError(
            "research text binding evidence is missing or duplicated"
        )
    return expected_text


def _parse_document_reference(
    ref: dict[str, object],
    proof: MarketDataEvidence,
    version: str,
    expected_text: Mapping[str, dict[str, object]],
) -> None:
    from research_system.market_data.research_archive import (
        research_publication_projection,
    )

    ref.update(research_publication_projection(proof))
    if version not in _DOCUMENT_VERSIONS:
        return
    # Reports use the frozen excerpt, without dereferencing the source URL.
    metadata = proof.metadata_json or {}
    ref.update(
        {
            "title": proof.title,
            "content": proof.inline_content,
            "content_ref": proof.content_ref,
            "observed_at": as_aware_utc(proof.observed_at).isoformat(),
            "evidence_mode": metadata.get("evidence_mode"),
            "proof_basis": metadata.get("proof_basis"),
            "source_kind": "research_document",
        }
    )
    if proof.evidence_key in expected_text:
        from research_system.market_data.research_archive_text import (
            ResearchTextError,
            verified_text_projection,
        )

        try:
            ref.update(
                verified_text_projection(proof, expected_text[proof.evidence_key])
            )
        except ResearchTextError as exc:
            raise BundleIntegrityError(exc.code) from None


def _source_references(slot: _StoredSlot, version: str) -> list[dict[str, object]]:
    expected_text = _parse_text_bindings(slot)
    refs: list[dict[str, object]] = []
    for proof in slot.evidence:
        if slot.strict and proof.grade not in {
            EvidenceGrade.A.value,
            EvidenceGrade.B.value,
        }:
            raise BundleIntegrityError(
                f"snapshot {slot.snapshot.id} now has grade C evidence"
            )
        if (
            slot.strict
            and proof.grade == EvidenceGrade.B.value
            and not proof.immutable_proof
        ):
            raise BundleIntegrityError(
                f"grade B evidence for {slot.snapshot.id} has no immutable proof"
            )
        ref: dict[str, object] = {
            "type": "market_data_evidence",
            "id": proof.id,
            "provider": proof.provider,
            "url": proof.source_url,
            "content_hash": proof.content_hash,
            "grade": proof.grade,
            "published_at": as_aware_utc(proof.published_at).isoformat(),
        }
        if proof.source_kind == "research_document":
            _parse_document_reference(ref, proof, version, expected_text)
        refs.append(ref)
    return refs


def _parse_native_facts(
    context: _BundleRead,
    contract: DimensionContract,
    slot: _StoredSlot,
) -> tuple[dict[str, object], str]:
    snapshot = slot.snapshot
    projection_version = context.projection_version
    raw = native_payload(snapshot, version=projection_version)
    quality = native_quality(snapshot)
    native_result = project_native_result(snapshot, version=projection_version)
    audit_payload: dict[str, object] = {
        "evidence_grade": snapshot.evidence_grade,
        "validation": parse_record(snapshot.validation_json),
        "normalized_payload_hash": snapshot.content_hash,
    }
    if contract.dimension == "0_basic":
        audit_payload["normalized_payload"] = {
            key: value
            for key, value in slot.payload.items()
            if key not in {"_uzi_top_level_fields", "_uzi_raw_result"}
        }
    facts: dict[str, object] = {
        **raw,
        "availability": quality,
        "_uzi_raw_result": native_result,
        "_market_data_audit": audit_payload,
    }
    facts.update(
        native_transport_facts(
            snapshot,
            evidence=slot.evidence,
            cutoff_at=as_aware_utc(context.bundle.cutoff_at),
            projection_version=projection_version,
        )
    )
    return facts, quality


def _project_slot(
    context: _BundleRead,
    contract: DimensionContract,
    slot: _StoredSlot,
    refs: list[dict[str, object]],
) -> _ProjectedSnapshot:
    snapshot = slot.snapshot
    observe_snapshot(
        snapshot,
        registry=context.registry,
        evidence=slot.evidence,
        series=slot.series,
        usage="bundle_materialized",
    )
    if context.uses_uzi_gate:
        facts, quality = _parse_native_facts(context, contract, slot)
    else:
        facts, quality = slot.payload, snapshot.status
    if slot.series:
        facts["_series_points"] = [
            {
                "series_key": point.series_key,
                "point_at": as_aware_utc(point.point_at).isoformat(),
                "effective_at": as_aware_utc(point.effective_at).isoformat(),
                "published_at": as_aware_utc(point.published_at).isoformat(),
                "value": point.value_json,
                "content_hash": point.content_hash,
            }
            for point in slot.series
        ]
    return {
        "snapshot_type": contract.snapshot_type,
        "dimension": contract.dimension,
        "dimension_id": contract.dimension,
        "snapshot_id": snapshot.id,
        "symbol": snapshot.symbol,
        "query": snapshot.symbol,
        "snapshot_date": context.bundle.as_of_date.isoformat(),
        "facts": facts,
        "availability_status": snapshot.status,
        "quality_status": quality,
        "evidence_grade": snapshot.evidence_grade,
        "content_hash": snapshot.content_hash,
        "contract_version": snapshot.contract_version,
        "effective_at": as_aware_utc(snapshot.effective_at).isoformat(),
        "published_at": as_aware_utc(snapshot.published_at).isoformat(),
        "observed_at": as_aware_utc(snapshot.observed_at).isoformat(),
        "field_sources": snapshot.field_sources_json,
        "query_manifest": snapshot.query_manifest_json,
        "source_refs": refs,
        "source": {
            "skill": "market_data_bundle",
            "vendor": refs[0]["provider"] if refs else "database",
            "from_cache": False,
            "source_id": snapshot.id,
            "dim": contract.dimension,
        },
    }


def _select_owned_bonus_fields(snapshots: Sequence[_ProjectedSnapshot]) -> None:
    from research_system.runtime.domain_packs.finance import finance

    bonus_inputs = finance.bonus_inputs
    BONUS_OWNERS = bonus_inputs.BONUS_OWNERS
    read_owner_observation = bonus_inputs.read_owner_observation

    for bonus_key, owner_kind in BONUS_OWNERS.items():
        has_owner_obs = any(
            read_owner_observation(row, bonus_key) is not None
            for row in snapshots
            if row["snapshot_type"] == owner_kind
        )
        if not has_owner_obs:
            continue
        for row in snapshots:
            if row["snapshot_type"] == owner_kind:
                continue
            facts = row["facts"]
            spill = facts.get("_uzi_top_level_fields")
            if isinstance(spill, dict) and bonus_key in spill:
                trimmed = {k: v for k, v in spill.items() if k != bonus_key}
                if trimmed:
                    facts["_uzi_top_level_fields"] = trimmed
                else:
                    facts.pop("_uzi_top_level_fields", None)


def _verify_manifest(
    bundle: MarketDataBundle, items: list[MarketDataBundleItem]
) -> None:
    manifest_rows = [
        {
            "dimension": item.dimension,
            "ordinal": item.ordinal,
            "snapshot_id": item.snapshot_id,
            "content_hash": item.snapshot_content_hash,
            "status": item.snapshot_status,
            "evidence_grade": item.evidence_grade,
        }
        for item in items
    ]
    calculated_hash = bundle_manifest_hash(
        symbol=bundle.symbol,
        market=bundle.market,
        as_of_date=bundle.as_of_date,
        cutoff_at=as_aware_utc(bundle.cutoff_at),
        contract_version=bundle.contract_version,
        items=manifest_rows,
    )
    if calculated_hash != bundle.manifest_hash:
        raise BundleIntegrityError("bundle manifest hash verification failed")


class BundleMaterializer:
    def __init__(
        self,
        repository: MarketDataRepository,
        *,
        registry: DimensionRegistry = DEFAULT_DIMENSION_REGISTRY,
    ) -> None:
        self.repository = repository
        self.registry = registry

    def materialize(
        self,
        bundle_id: str,
        *,
        projection_version: str = PROJECTION_VERSION,
        evidence_bindings: list[dict[str, Any]] | None = None,
    ) -> MaterializedBundle:
        context, items = self._parse_bundle(bundle_id, projection_version)
        bundle = context.bundle
        snapshots: list[_ProjectedSnapshot] = []
        sources: dict[str, dict[str, object]] = {}
        resolved: dict[str, MarketDataSnapshot] = {}
        for contract, item in zip(context.registry, items, strict=True):
            slot = self._read_slot(context, contract, item, evidence_bindings)
            resolved[contract.dimension] = slot.snapshot
            refs = _source_references(slot, projection_version)
            for proof, ref in zip(slot.evidence, refs, strict=True):
                sources.setdefault(proof.id, ref)
            snapshots.append(_project_slot(context, contract, slot, refs))

        _verify_manifest(bundle, items)
        require_company_profile_dependencies(resolved)
        if context.uses_uzi_gate and projection_version in _BONUS_VERSIONS:
            _select_owned_bonus_fields(snapshots)
        return MaterializedBundle.model_validate(
            {
                "bundle_id": bundle.id,
                "symbol": bundle.symbol,
                "market": bundle.market,
                "as_of_date": bundle.as_of_date,
                "cutoff_at": as_aware_utc(bundle.cutoff_at),
                "contract_version": bundle.contract_version,
                "manifest_hash": bundle.manifest_hash,
                "snapshots": snapshots,
                "source_refs": list(sources.values()),
            }
        )

    def _parse_bundle(
        self, bundle_id: str, version: str
    ) -> tuple[_BundleRead, list[MarketDataBundleItem]]:
        bundle = self.repository.require_bundle(bundle_id)
        if (
            bundle.status != BundleStatus.PUBLISHED.value
            or bundle.invalidated_at is not None
        ):
            raise BundleIntegrityError(f"bundle {bundle_id} is invalidated")
        materialization_registry = self.registry
        if bundle.contract_version != materialization_registry.contract_version:
            if not (
                is_supported_uzi_contract_version(bundle.contract_version)
                and is_supported_uzi_contract_version(
                    materialization_registry.contract_version
                )
            ):
                raise BundleIntegrityError(
                    "bundle contract mismatch: "
                    f"{bundle.contract_version} != "
                    f"{materialization_registry.contract_version}"
                )
            # Read frozen bundles with the rules that were current when they
            # were created. A new native-only registry must not rewrite them.
            materialization_registry = registry_for_contract_version(
                bundle.contract_version
            )
        items = self.repository.list_bundle_items(bundle.id)
        if len(items) != len(materialization_registry):
            raise BundleIntegrityError(
                f"bundle has {len(items)} items; expected {len(materialization_registry)}"
            )

        coverage = parse_record(bundle.coverage_json)
        degraded = (
            coverage.get("report_generatable") is True
            and coverage.get("quality") == "degraded"
        )
        return _BundleRead(
            bundle,
            materialization_registry,
            version,
            is_supported_uzi_contract_version(bundle.contract_version),
            degraded,
        ), items

    def _read_slot(
        self,
        context: _BundleRead,
        contract: DimensionContract,
        item: MarketDataBundleItem,
        bindings: Sequence[Mapping[str, Any]] | None,
    ) -> _StoredSlot:
        bundle = context.bundle
        if item.ordinal != contract.ordinal or item.dimension != contract.dimension:
            raise BundleIntegrityError(
                "bundle item order does not match the 22-slot contract"
            )
        snapshot = self.repository.require_snapshot(item.snapshot_id)
        _verify_snapshot_identity(bundle, item, snapshot)
        series = self.repository.list_snapshot_series_points(snapshot.id)
        try:
            evidence = (
                self.repository.list_snapshot_evidence(snapshot.id)
                if bindings is None
                else load_bound_evidence(self.repository, snapshot.id, bindings)
            )
        except ValueError as exc:
            raise BundleIntegrityError(str(exc)) from exc
        pit_errors = snapshot_pit_visibility_errors(
            self.repository,
            snapshot,
            as_aware_utc(bundle.cutoff_at),
            evidence=evidence,
            series_points=series,
        )
        if pit_errors:
            raise BundleIntegrityError(
                f"snapshot {snapshot.id} crosses the PIT cutoff: "
                + "; ".join(pit_errors)
            )
        slot = _parse_stored_slot(context, item, snapshot, evidence, series)
        _verify_slot_status(context, contract, item, slot)
        conflicts = self.repository.list_open_conflicts(
            symbol=bundle.symbol,
            market=bundle.market,
            dimension=item.dimension,
            as_of_date=bundle.as_of_date,
            snapshot_id=snapshot.id,
        )
        if conflicts and not context.uses_uzi_gate:
            raise BundleIntegrityError(
                f"snapshot {snapshot.id} has an unresolved conflict"
            )

        if slot.strict and len(evidence) < contract.min_evidence_count:
            raise BundleIntegrityError(
                f"snapshot {snapshot.id} lacks required evidence"
            )
        _verify_fund_slot(slot, context.registry)
        return slot


__all__ = [
    "BundleIntegrityError",
    "BundleMaterializer",
    "BundlePublicationError",
    "BundlePublisher",
    "CompanyProfileDependencyError",
    "IncompleteBundleError",
    "bundle_manifest_hash",
]
