from datetime import UTC, date, datetime, timedelta
from unittest.mock import Mock

import pytest

from research_system.market_data.bundles import BundleMaterializer
from research_system.market_data.contracts import (
    CONTRACT_VERSION,
    LEGACY_UZI_CONTRACT_VERSIONS,
)
from research_system.market_data.models import MarketDataBundle, ReportDataManifest
from research_system.market_data.report_inputs import (
    ManifestWriter,
    ReportInputError,
    pin_report_runtime,
    verify_revision,
)
from research_system.market_data.report_manifest_store import ManifestIdentity
from research_system.market_data.repository import MarketDataRepository

DAY = date(2026, 11, 16)
NOW = datetime(2026, 11, 16, 18, tzinfo=UTC)


def writer(repository: MarketDataRepository) -> ManifestWriter:
    return ManifestWriter(repository, Mock(spec=BundleMaterializer), "CN_EQUITY", DAY, NOW, None, {}, {})


def test_version_order_precedes_symbol_alias() -> None:
    repo = Mock(spec=MarketDataRepository)
    found = MarketDataBundle(status="published", cutoff_at=NOW)
    repo.latest_bundle.side_effect = [None, None, found]
    assert writer(repo).select_bundle("600519") is found
    assert [
        (call.kwargs["contract_version"], call.kwargs["symbol"]) for call in repo.latest_bundle.call_args_list
    ] == [
        (CONTRACT_VERSION, "600519"),
        (CONTRACT_VERSION, "600519.SH"),
        (min(LEGACY_UZI_CONTRACT_VERSIONS), "600519"),
    ]


def test_future_bundle_rejected_before_materialization() -> None:
    repo = Mock(spec=MarketDataRepository)
    repo.latest_bundle.return_value = MarketDataBundle(
        status="published", cutoff_at=NOW + timedelta(seconds=1)
    )
    with pytest.raises(ReportInputError) as error:
        writer(repo).select_bundle("600519")
    assert error.value.code == "bundle_cutoff_not_reached"
    repo.list_bundle_items.assert_not_called()


def test_existing_frozen_identity_is_reused() -> None:
    repo = Mock(spec=MarketDataRepository)
    existing = ReportDataManifest(status="frozen", manifest_hash="a" * 64)
    repo.find_report_manifest_by_hash.return_value = existing
    identity = ManifestIdentity(CONTRACT_VERSION, "single_stock", DAY, NOW, {})
    item = {"ordinal": 0, "bundle_id": "a", "symbol": "600519"}
    assert writer(repo).store_manifest("t", "u", identity, existing.manifest_hash, [item], []) is existing
    repo.add_report_manifest.assert_not_called()
    repo.add_report_manifest_item.assert_not_called()


def test_parent_dependency_change_blocks_revision() -> None:
    dependency = {
        "ordinal": 0,
        "dependency_kind": "fund_top_holdings",
        "symbol": "020464",
        "market": "CN_FUND",
        "bundle_id": "b",
        "bundle_manifest_hash": "b" * 64,
        "snapshot_id": "parent",
        "snapshot_content_hash": "a" * 64,
        "context": {},
    }
    stock = {"symbol": "600519", "bundle_manifest_hash": "c" * 64, "context": {}}
    manifest = {"dependencies": [dependency], "items": [stock]}
    with pytest.raises(ReportInputError) as error:
        verify_revision(manifest, [stock], [{**dependency, "snapshot_id": "other"}])
    assert error.value.code == "report_revision_dependency_changed"
    with pytest.raises(ReportInputError) as unchanged:
        verify_revision(manifest, [stock], [dependency])
    assert unchanged.value.code == "report_revision_inputs_unchanged"
    verify_revision(manifest, [{**stock, "bundle_manifest_hash": "d" * 64}], [dependency])


def test_runtime_pin_mismatch_keeps_both_identities() -> None:
    requested = {"prompt_hash": "a" * 64}
    actual = {"prompt_hash": "b" * 64}
    pinned = pin_report_runtime(actual, requested)
    assert pinned["prompt_hash"] == requested["prompt_hash"]
    assert pinned["runtime_actual"] == actual
    assert pinned["runtime_pin_mismatches"] == ["prompt_hash"]
