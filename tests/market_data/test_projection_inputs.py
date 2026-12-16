"""Check the stored and in-memory inputs used by company profile projections."""

from __future__ import annotations

from dataclasses import asdict
from types import SimpleNamespace

import pytest

from research_system.market_data.company_profile_dependencies import native_result_hash
from research_system.market_data.contracts import canonical_hash
from research_system.market_data.models import MarketDataSnapshot
from research_system.market_data.native_projection import (
    LEGACY_PROJECTION_VERSION,
    PROJECTION_VERSIONS,
    V3_PROJECTION_VERSION,
    NativeSnapshotView,
    native_payload,
    native_quality,
    project_native_result,
)
from research_system.market_data.uzi_gate import native_snapshot_usable


def profile_view() -> NativeSnapshotView:
    return NativeSnapshotView(
        payload_json={"raw": {}, "_uzi_raw_result": {"data": {"industry": "recorded", "price": 0}}},
        query_manifest_json={"pit_safe": True},
        source_version="recorded",
        validation_json={"native_available": True},
        status="available",
        dimension="0_basic",
    )


@pytest.mark.parametrize("version", sorted(PROJECTION_VERSIONS))
def test_versioned_profile_matches_row_and_external_input(version: str) -> None:
    view = profile_view()
    fields = asdict(view)
    stored = MarketDataSnapshot(**fields)
    external = SimpleNamespace(**fields)
    original = project_native_result(external, version=version)
    for row in (view, stored):
        assert project_native_result(row, version=version) == original
        assert native_snapshot_usable(row) == native_snapshot_usable(external)
    assert asdict(view) == fields


def test_receipt_uses_frozen_projection_when_raw_is_empty() -> None:
    view = profile_view()
    fields = asdict(view)
    assert native_payload(view, version=LEGACY_PROJECTION_VERSION) == {}
    assert native_payload(view, version=V3_PROJECTION_VERSION) == {"industry": "recorded", "price": 0}
    expected = canonical_hash(project_native_result(view, version=V3_PROJECTION_VERSION))
    for row in (view, fields, MarketDataSnapshot(**fields), SimpleNamespace(**fields)):
        assert native_result_hash(row) == expected


def test_external_validation_precedes_lazy_status() -> None:
    reads: list[str] = []

    class ValidationOnly:
        @property
        def validation_json(self) -> dict[str, str]:
            reads.append("validation")
            return {"requested_status": "Partial"}

        @property
        def status(self) -> str:
            raise AssertionError("status must stay lazy")

    assert native_quality(ValidationOnly()) == "partial"
    assert reads == ["validation"]


def test_projection_does_not_mask_external_read_error() -> None:
    class ExpiredInput:
        @property
        def payload_json(self) -> dict[str, object]:
            raise LookupError("payload expired")

    with pytest.raises(LookupError, match="payload expired"):
        native_payload(ExpiredInput(), version=V3_PROJECTION_VERSION)
