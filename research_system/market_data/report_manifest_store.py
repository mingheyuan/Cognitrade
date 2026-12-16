"""Read a pinned manifest and verify its original bundle and evidence membership."""

from __future__ import annotations

from collections.abc import Mapping, MutableMapping, Sequence
from dataclasses import dataclass
from datetime import date, datetime
from typing import Any

from research_system.common.records import parse_record
from research_system.common.timeutil import as_aware_utc
from research_system.market_data.bundles import BundleMaterializer
from research_system.market_data.contracts import (
    canonical_hash,
    is_supported_uzi_contract_version,
)
from research_system.market_data.evidence_bindings import freeze_evidence_bindings
from research_system.market_data.fund_report_dependencies import (
    dependency_hash_row,
    load_manifest_dependencies,
)
from research_system.market_data.models import (
    MarketDataBundle,
    MarketDataBundleItem,
    ReportDataManifest,
    ReportDataManifestItem,
)
from research_system.market_data.native_projection import (
    LEGACY_PROJECTION_VERSION,
    PROJECTION_VERSIONS,
)
from research_system.market_data.quant_auxiliary import (
    find_quant_auxiliary_binding,
    load_quant_auxiliary_recording,
    raw_quant_inputs_from_bundle,
)
from research_system.market_data.report_manifests import (
    ReportInputError,
    report_symbol_key,
)
from research_system.market_data.repository import MarketDataRepository
from research_system.market_data.research_readiness import report_input_readiness


def materialize_quant_auxiliary(
    repository: MarketDataRepository,
    item: MutableMapping[str, Any],
    *,
    bundle: MarketDataBundle,
    projection_version: str | None,
    freeze: bool,
) -> None:
    """Keep only the binding in the hashed context; recording is artifact input.

    The existing artifact-backed report_data_manifest transport writes this
    independent recording once, not into raw data, model prompts or graph
    snapshots. Loading an old manifest never selects newer responses.
    """
    bundle_items = repository.list_bundle_items(bundle.id)
    raw = raw_quant_inputs_from_bundle(
        repository,
        symbol=bundle.symbol,
        bundle_items=bundle_items,
        projection_version=projection_version,
        cutoff_at=as_aware_utc(bundle.cutoff_at),
        evidence_bindings=item["context"].get("evidence_bindings"),
    )
    if freeze:
        binding = find_quant_auxiliary_binding(
            repository, raw=raw, as_of_date=bundle.as_of_date, cutoff_at=as_aware_utc(bundle.cutoff_at)
        )
        item["context"]["native_quant_auxiliary"] = binding
    else:
        binding = item["context"].get("native_quant_auxiliary")
        if not isinstance(binding, Mapping):
            raise ReportInputError("native_quant_binding_missing", "冻结辅助输入绑定缺失")
    item["native_quant_auxiliary_recording"] = load_quant_auxiliary_recording(
        repository,
        binding=binding,
        raw=raw,
        cutoff_at=as_aware_utc(bundle.cutoff_at),
    )


@dataclass(frozen=True, slots=True)
class ManifestIdentity:
    contract_version: str
    report_kind: str
    as_of_date: date
    evaluation_at: datetime
    workflow_pins: Mapping[str, Any]

    def content_hash(
        self, items: Sequence[Mapping[str, Any]], dependencies: Sequence[Mapping[str, Any]]
    ) -> str:
        payload: dict[str, object] = {
            "contract_version": self.contract_version,
            "report_kind": self.report_kind,
            "as_of_date": self.as_of_date.isoformat(),
            "evaluation_at": self.evaluation_at.isoformat(),
            "workflow_pins": dict(self.workflow_pins),
            "items": [
                {
                    "ordinal": item["ordinal"],
                    "symbol": item["symbol"],
                    "market": item["market"],
                    "bundle_id": item["bundle_id"],
                    "bundle_manifest_hash": item["bundle_manifest_hash"],
                    "weight": item["weight"],
                    "context": item["context"],
                }
                for item in items
            ],
        }
        # The original equity-only format did not include a dependency key.
        if dependencies:
            payload["dependencies"] = [dependency_hash_row(item) for item in dependencies]
        return canonical_hash(payload)


@dataclass(frozen=True, slots=True)
class StoredBundle:
    item: ReportDataManifestItem
    bundle: MarketDataBundle
    data: MutableMapping[str, Any]


def require_frozen_manifest(
    repository: MarketDataRepository, manifest_id: str, expected_hash: str, owner_tenant: str, owner_user: str
) -> ReportDataManifest:
    manifest = repository.get_report_manifest(str(manifest_id or "").strip())
    if manifest is None or manifest.tenant_id != owner_tenant or manifest.user_id != owner_user:
        raise ReportInputError(
            "report_manifest_not_found",
            "冻结的报告输入不存在或不属于当前主体",
        )
    if manifest.manifest_hash != expected_hash:
        raise ReportInputError(
            "report_manifest_hash_mismatch",
            "请求中的报告 manifest hash 与数据库记录不一致",
        )
    if manifest.status != "frozen" or manifest.invalidated_at is not None:
        raise ReportInputError(
            "report_manifest_invalidated",
            "冻结的报告输入已失效",
        )
    if not is_supported_uzi_contract_version(manifest.contract_version):
        raise ReportInputError(
            "report_manifest_contract_mismatch",
            "冻结的报告输入契约版本已不受当前运行时支持",
        )
    return manifest


def read_stored_bundles(repository: MarketDataRepository, manifest: ReportDataManifest) -> list[StoredBundle]:
    stored_items = repository.list_report_manifest_items(manifest.id)
    if not stored_items:
        raise ReportInputError(
            "report_manifest_empty",
            "数据库中的报告 manifest 没有 Bundle",
        )
    stored_rows: list[StoredBundle] = []
    for item in stored_items:
        bundle = repository.get_bundle(item.bundle_id)
        if bundle is None or bundle.status != "published" or bundle.invalidated_at is not None:
            raise ReportInputError(
                "published_bundle_invalidated",
                f"{item.symbol} 的冻结 Bundle 已失效",
            )
        if bundle.manifest_hash != item.bundle_manifest_hash:
            raise ReportInputError(
                "report_bundle_hash_mismatch",
                f"{item.symbol} 的冻结 Bundle hash 与 manifest item 不一致",
            )
        stored_rows.append(
            StoredBundle(
                item,
                bundle,
                {
                    "ordinal": item.ordinal,
                    "symbol": item.symbol,
                    "market": item.market,
                    "bundle_id": bundle.id,
                    "bundle_manifest_hash": bundle.manifest_hash,
                    "weight": item.weight,
                    "context": parse_record(item.context_json),
                },
            )
        )

    return stored_rows


def parse_bundle_summary(
    bundle: MarketDataBundle, bundle_items: Sequence[MarketDataBundleItem]
) -> Mapping[str, Any]:
    bundle_coverage = parse_record(bundle.coverage_json)
    return {
        "bundle_id": bundle.id,
        "symbol": bundle.symbol,
        "market": bundle.market,
        "as_of_date": bundle.as_of_date.isoformat(),
        "cutoff_at": as_aware_utc(bundle.cutoff_at).isoformat(),
        "contract_version": bundle.contract_version,
        "status": bundle.status,
        "report_ready": bool(bundle_coverage.get("report_ready")),
        "report_generatable": bool(bundle_coverage.get("report_generatable")),
        "quality": bundle_coverage.get("quality") or "strict",
        "gate_policy": bundle_coverage.get("gate_policy"),
        "uzi_integrity": parse_record(bundle_coverage.get("uzi_integrity")),
        "uzi_integrity_by_profile": parse_record(bundle_coverage.get("uzi_integrity_by_profile")),
        "audit_ready": bool(bundle_coverage.get("audit_ready")),
        "degraded_dimension_count": int(bundle_coverage.get("degraded_dimension_count") or 0),
        "expected_dimension_count": bundle.expected_dimension_count,
        "ready_dimension_count": bundle.ready_dimension_count,
        "available_count": bundle.available_count,
        "verified_empty_count": bundle.verified_empty_count,
        "manifest_hash": bundle.manifest_hash,
        "revision": bundle.revision,
        "items": [
            {
                "dimension_id": row.dimension,
                "ordinal": row.ordinal,
                "snapshot_id": row.snapshot_id,
                "content_hash": row.snapshot_content_hash,
                "availability_status": row.snapshot_status,
                "evidence_grade": row.evidence_grade,
            }
            for row in bundle_items
        ],
    }


def verify_references(
    repository: MarketDataRepository,
    stored_rows: Sequence[StoredBundle],
    manifest: ReportDataManifest,
    pins: Mapping[str, Any],
) -> None:
    from research_system.market_data.reference_validation import (
        validate_bundle_reference,
    )

    for stored in stored_rows:
        validate_bundle_reference(
            repository,
            stored.bundle,
            evidence_bindings=stored.data["context"].get("evidence_bindings"),
            known_at=manifest.frozen_at,
        )
        if pins.get("native_quant_auxiliary_version"):
            materialize_quant_auxiliary(
                repository,
                dict(stored.data),
                bundle=stored.bundle,
                projection_version=pins.get("snapshot_projection_version"),
                freeze=False,
            )


def load_frozen_manifest(
    repository: MarketDataRepository,
    manifest: ReportDataManifest,
    symbols: Sequence[str] | None,
    reference_only: bool,
) -> Mapping[str, Any]:
    if manifest.as_of_date is None:
        raise ReportInputError(
            "report_manifest_as_of_invalid",
            "数据库中的报告 manifest 缺少日期",
        )

    stored_rows = read_stored_bundles(repository, manifest)
    manifest_items = [stored.data for stored in stored_rows]
    frozen_dependencies = load_manifest_dependencies(
        repository=repository,
        manifest=manifest,
        stock_items=manifest_items,
        reference_only=reference_only,
    )
    identity = ManifestIdentity(
        manifest.contract_version,
        manifest.report_kind,
        manifest.as_of_date,
        as_aware_utc(manifest.evaluation_at),
        parse_record(manifest.workflow_pins_json),
    )
    if identity.content_hash(manifest_items, frozen_dependencies) != manifest.manifest_hash:
        raise ReportInputError(
            "report_manifest_integrity_mismatch", "数据库中的报告 manifest 未通过内容哈希校验"
        )
    requested = {report_symbol_key(symbol) for symbol in symbols} if symbols else set()
    selected = [
        stored for stored in stored_rows if not requested or report_symbol_key(stored.item.symbol) in requested
    ]
    if requested and requested != {report_symbol_key(stored.item.symbol) for stored in selected}:
        raise ReportInputError("report_manifest_item_missing", "冻结 manifest 中没有所选标的")
    if reference_only:
        verify_references(repository, stored_rows, manifest, identity.workflow_pins)
        return {
            "manifest_id": manifest.id,
            "manifest_hash": manifest.manifest_hash,
            "report_kind": manifest.report_kind,
            "contract_version": manifest.contract_version,
            "status": manifest.status,
            "as_of_date": manifest.as_of_date.isoformat(),
            "items": manifest_items,
            "dependencies": frozen_dependencies,
            "validation_mode": "immutable_reference",
        }
    return restore_selected_bundles(repository, manifest, identity, selected, frozen_dependencies)


def restore_selected_bundles(
    repository: MarketDataRepository,
    manifest: ReportDataManifest,
    identity: ManifestIdentity,
    selected: Sequence[StoredBundle],
    frozen_dependencies: Sequence[Mapping[str, Any]],
) -> Mapping[str, Any]:
    session = repository.session
    materializer = BundleMaterializer(repository)
    frozen_items: list[dict[str, Any]] = []
    legacy_evidence_membership = False
    manifest_id_val = manifest.id
    manifest_hash_val = manifest.manifest_hash
    manifest_report_kind = manifest.report_kind
    manifest_status = manifest.status
    manifest_contract_version = manifest.contract_version
    manifest_evaluation_at = identity.evaluation_at.isoformat()
    manifest_as_of_date = identity.as_of_date.isoformat()
    manifest_frozen_at = manifest.frozen_at
    workflow_pins = identity.workflow_pins
    projection_version = str(workflow_pins.get("snapshot_projection_version") or LEGACY_PROJECTION_VERSION)
    if projection_version not in PROJECTION_VERSIONS:
        raise ReportInputError("snapshot_projection_unsupported", "冻结输入的投影版本不可用")
    selected_specs = [(stored.bundle.id, stored.data) for stored in selected]
    session.expunge_all()
    for bundle_id, manifest_item in selected_specs:
        frozen, legacy = restore_bundle(
            repository,
            materializer,
            bundle_id,
            manifest_item,
            projection_version,
            manifest_frozen_at,
            bool(workflow_pins.get("native_quant_auxiliary_version")),
        )
        frozen_items.append(frozen)
        legacy_evidence_membership |= legacy
        session.expunge_all()
    return {
        "manifest_id": manifest_id_val,
        "manifest_hash": manifest_hash_val,
        "kind": "single" if len(frozen_items) == 1 else "portfolio",
        "report_kind": manifest_report_kind,
        "status": manifest_status,
        "contract_version": manifest_contract_version,
        "evaluation_at": manifest_evaluation_at,
        "as_of_date": manifest_as_of_date,
        "workflow_pins": workflow_pins,
        "items": frozen_items,
        "input_preflight": report_input_readiness(
            frozen_items,
            {
                **workflow_pins,
                "snapshot_projection_version": projection_version,
            },
        ),
        **(
            {
                "reproducibility": {
                    "evidence_binding_mode": "legacy_time_bounded",
                    "exact_evidence_membership": False,
                    "limitation": "旧 Manifest 未固定证据关系集合；按原冻结时间约束读取，不导入后来关联，但不能证明与最初物化输入逐字节相同。",
                }
            }
            if legacy_evidence_membership
            else {}
        ),
        **({"dependencies": frozen_dependencies} if frozen_dependencies else {}),
    }


def restore_bundle(
    repository: MarketDataRepository,
    materializer: BundleMaterializer,
    bundle_id: str,
    manifest_item: Mapping[str, Any],
    projection_version: str,
    manifest_frozen_at: datetime,
    load_auxiliary: bool,
) -> tuple[dict[str, Any], bool]:
    bundle = repository.get_bundle(bundle_id)
    if bundle is None:
        raise ReportInputError(
            "report_manifest_bundle_missing",
            "冻结 manifest 指向的股票 Bundle 不存在",
        )
    bundle_items = repository.list_bundle_items(bundle.id)
    bindings = manifest_item["context"].get("evidence_bindings")
    if bindings is None:
        legacy_evidence_membership = True
        if projection_version != LEGACY_PROJECTION_VERSION:
            raise ReportInputError("report_evidence_bindings_missing", "冻结输入缺少证据关系版本")
        # Old records did not pin the relationship set. Bound the
        # append-only links to the original freeze time; never
        # import evidence associated by subsequent collection.
        bindings = freeze_evidence_bindings(
            repository, (row.snapshot_id for row in bundle_items), known_at=manifest_frozen_at
        )
    else:
        legacy_evidence_membership = False
    materialized = materializer.materialize(
        bundle.id,
        projection_version=projection_version,
        evidence_bindings=bindings,
    )
    frozen = {
        **manifest_item,
        "bundle": parse_bundle_summary(bundle, bundle_items),
        "snapshots": [dict(row) for row in materialized.snapshots],
        "source_refs": [dict(row) for row in materialized.source_refs],
        "contract_version": bundle.contract_version,
    }
    if load_auxiliary:
        materialize_quant_auxiliary(
            repository, frozen, bundle=bundle, projection_version=projection_version, freeze=False
        )
    return frozen, legacy_evidence_membership
