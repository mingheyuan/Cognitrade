from datetime import UTC, date, datetime
from typing import Any

import pytest

from research_system.market_data.bundles import bundle_manifest_hash
from research_system.market_data.report_inputs import (
    ReportInputError,
    bundle_hashes_for_symbols,
    normalize_manifest,
    slots_for_manifest,
    validate_bundle_only_input,
)


def make_manifest() -> dict[str, Any]:
    day = date(2026, 8, 20)
    cutoff = datetime(2026, 8, 20, 16, tzinfo=UTC)
    row = {
        "dimension": "0_basic",
        "snapshot_id": "snap",
        "ordinal": 0,
        "content_hash": "1" * 64,
        "status": "available",
        "evidence_grade": "B",
    }
    digest = bundle_manifest_hash(
        symbol="600519.SH",
        market="CN_EQUITY",
        as_of_date=day,
        cutoff_at=cutoff,
        contract_version="test-v1",
        items=[row],
    )
    bundle = {
        "bundle_id": "b1",
        "symbol": "600519.SH",
        "market": "CN_EQUITY",
        "as_of_date": day.isoformat(),
        "cutoff_at": "2026-08-20T16:00:00Z",
        "contract_version": "test-v1",
        "status": "published",
        "report_ready": True,
        "items": [{**row, "dimension_id": "0_basic"}],
        "manifest_hash": digest,
    }
    snapshot = {
        **row,
        "_market_data": {"symbol": "600519", "dimension_id": "0_basic"},
        "source_refs": [{"id": "e1", "type": "source"}],
        "contract_version": "test-v1",
    }
    return {
        "manifest_id": "m1",
        "manifest_hash": "2" * 64,
        "contract_version": "test-v1",
        "status": "frozen",
        "as_of_date": day.isoformat(),
        "items": [{"symbol": "600519.SH", "bundle": bundle, "snapshots": [snapshot]}],
    }


def test_projected_report_retains_count_and_symbol_alias() -> None:
    manifest = normalize_manifest(make_manifest(), expected_symbols=["600519"])
    slots = slots_for_manifest(manifest, symbols=["600519"])
    projected = slots["report_data_manifest"]
    assert projected["items"][0]["expected_dimension_count"] == 1
    assert "snapshots" not in projected["items"][0]
    assert bundle_hashes_for_symbols(projected, ["600519"]) == {
        "600519": slots["market_data_bundle"]["manifest_hash"]
    }
    validate_bundle_only_input(
        snapshots=slots["snapshots"], manifest=projected, bundle=slots["market_data_bundle"]
    )


@pytest.mark.parametrize(
    ("field", "value", "expected"),
    [
        ("content_hash", "b" * 64, "bundle_snapshot_hash_mismatch"),
        ("source_refs", [], "bundle_snapshot_evidence_missing"),
        ("status", "data_gap", "bundle_snapshot_not_eligible"),
        ("contract_version", "v0", "bundle_snapshot_contract_mismatch"),
        ("symbol", "000858.SZ", "bundle_dimension_count_mismatch"),
    ],
)
def test_altered_supplied_row_cannot_use_embedded_copy(field: str, value: object, expected: str) -> None:
    manifest = make_manifest()
    altered = {**manifest["items"][0]["snapshots"][0], field: value}
    with pytest.raises(ReportInputError) as caught:
        validate_bundle_only_input(snapshots=[altered], manifest=manifest, bundle=None)
    assert caught.value.code == expected


def test_duplicate_dimension_precedes_hash_comparison() -> None:
    manifest = make_manifest()
    item = manifest["items"][0]
    item["bundle"]["expected_dimension_count"] = 2
    snapshot = {**item["snapshots"][0], "content_hash": "9" * 64}
    with pytest.raises(ReportInputError) as caught:
        validate_bundle_only_input(snapshots=[snapshot, snapshot], manifest=manifest, bundle=None)
    assert caught.value.code == "bundle_snapshot_dimension_duplicate"
