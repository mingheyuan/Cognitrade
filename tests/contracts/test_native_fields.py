"""Publication windows can prove an observed absence, never a missing query."""

from datetime import date, timedelta

import pytest

from research_system.contracts import native_fields
from research_system.market_data import native_field_contracts as market_fields


def test_market_exports_share_the_pinned_registry() -> None:
    assert native_fields.native_field_contracts is market_fields.native_field_contracts
    assert native_fields.native_field_quality is market_fields.native_field_quality
    assert native_fields.native_allowed_empty_fields is market_fields.native_allowed_empty_fields


@pytest.mark.parametrize("span", [178, 179, 180])
def test_proof_window_keeps_the_original_inclusive_event_threshold(span: int) -> None:
    start = date(2026, 1, 1)
    data = {
        "catalyst": [],
        "disclosures_count": 0,
        "events_query_coverage": {
            "start": start.isoformat(),
            "end": (start + timedelta(days=span)).isoformat(),
            "catalog_complete": True,
            "signal_extraction_complete": True,
            "fetched_count": 0,
        },
    }
    proof = native_fields.native_allowed_empty_fields("15_events", {"raw": data})
    assert ("catalyst" in proof) == (span >= 179)


@pytest.mark.parametrize("end", [None, "2026-02-30", 20260228])
def test_unusable_provider_dates_do_not_establish_an_empty_result(
    end: object, caplog: pytest.LogCaptureFixture,
) -> None:
    proof = native_fields.native_allowed_empty_fields(
        "16_lhb", {"lhb_query_coverage": {"start": "2026-01-01", "end": end}}
    )
    assert proof == {}
    assert "native_fields.invalid_window" in caplog.text
