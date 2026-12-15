from datetime import UTC, date, datetime
from unittest.mock import Mock, patch

import pytest

from research_system.market_data.bundles import BundleMaterializer
from research_system.market_data.contracts import CONTRACT_VERSION, canonical_hash
from research_system.market_data.models import (
    MarketDataBundle,
    ReportDataManifest,
    ReportDataManifestItem,
)
from research_system.market_data.native_projection import (
    LEGACY_PROJECTION_VERSION,
    PROJECTION_VERSION,
)
from research_system.market_data.report_inputs import ReportInputError
from research_system.market_data.report_manifest_store import (
    ManifestIdentity,
    load_frozen_manifest,
    require_frozen_manifest,
    restore_bundle,
)
from research_system.market_data.repository import MarketDataRepository

DAY = date(2026, 11, 16)
FROZEN = datetime(2026, 11, 16, 17, tzinfo=UTC)


def stored_manifest() -> ReportDataManifest:
    return ReportDataManifest(
        id="report",
        user_id="owner",
        tenant_id="tenant",
        status="frozen",
        manifest_hash="1" * 64,
        as_of_date=DAY,
        evaluation_at=FROZEN,
        contract_version=CONTRACT_VERSION,
        workflow_pins_json={},
        report_kind="single_stock",
        frozen_at=FROZEN,
    )


def test_ownership_check_precedes_hash_error() -> None:
    repo = Mock(spec=MarketDataRepository)
    repo.get_report_manifest.return_value = stored_manifest()
    with pytest.raises(ReportInputError) as error:
        require_frozen_manifest(repo, "report", "2" * 64, "tenant", "other")
    assert error.value.code == "report_manifest_not_found"


def test_stock_identity_omits_dependency_key_and_materialized_data() -> None:
    identity = ManifestIdentity(CONTRACT_VERSION, "single_stock", DAY, FROZEN, {"profile": "deep"})
    item = {
        "ordinal": 0,
        "symbol": "600519",
        "market": "CN_EQUITY",
        "bundle_id": "b",
        "bundle_manifest_hash": "3" * 64,
        "context": {},
        "weight": 1,
    }
    baseline = canonical_hash(
        {
            "contract_version": CONTRACT_VERSION,
            "report_kind": "single_stock",
            "as_of_date": DAY.isoformat(),
            "evaluation_at": FROZEN.isoformat(),
            "workflow_pins": {"profile": "deep"},
            "items": [item],
        }
    )
    assert identity.content_hash([{**item, "snapshots": [{"id": "s"}]}], []) == baseline


def test_unselected_item_still_requires_valid_pinned_hash() -> None:
    repo = Mock(spec=MarketDataRepository)
    repo.list_report_manifest_items.return_value = [
        ReportDataManifestItem(symbol="600519.SH", bundle_id="A", bundle_manifest_hash="1" * 64),
        ReportDataManifestItem(symbol="000858.SZ", bundle_id="B", bundle_manifest_hash="2" * 64),
    ]
    repo.get_bundle.side_effect = [
        MarketDataBundle(id="A", status="published", manifest_hash="1" * 64),
        MarketDataBundle(id="B", status="published", manifest_hash="3" * 64),
    ]
    with pytest.raises(ReportInputError) as error:
        load_frozen_manifest(repo, stored_manifest(), ["600519"], False)
    assert error.value.code == "report_bundle_hash_mismatch"
    assert "000858.SZ" in str(error.value)


def test_old_relations_are_bounded_by_the_original_freeze() -> None:
    repo = Mock(spec=MarketDataRepository)
    repo.get_bundle.return_value = MarketDataBundle(
        id="b", as_of_date=DAY, cutoff_at=FROZEN, coverage_json={}
    )
    repo.list_bundle_items.return_value = []
    materializer = Mock(spec=BundleMaterializer)
    materializer.materialize.return_value = Mock(snapshots=[], source_refs=[])
    with patch(
        "research_system.market_data.report_manifest_store.freeze_evidence_bindings", return_value=[]
    ) as bind:
        _, legacy = restore_bundle(
            repo, materializer, "b", {"context": {}}, LEGACY_PROJECTION_VERSION, FROZEN, False
        )
    assert legacy
    assert bind.call_args.kwargs["known_at"] == FROZEN
    assert materializer.materialize.call_args.kwargs["evidence_bindings"] == []


def test_modern_projection_cannot_reconstruct_missing_membership() -> None:
    repo = Mock(spec=MarketDataRepository)
    repo.get_bundle.return_value = MarketDataBundle(id="b")
    materializer = Mock(spec=BundleMaterializer)
    with pytest.raises(ReportInputError) as error:
        restore_bundle(repo, materializer, "b", {"context": {}}, PROJECTION_VERSION, FROZEN, False)
    assert error.value.code == "report_evidence_bindings_missing"
    materializer.materialize.assert_not_called()
