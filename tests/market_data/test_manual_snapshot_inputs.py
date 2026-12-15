"""Manual snapshot requests keep their cutoff and evidence validation boundaries."""

from datetime import timedelta

import pytest
from pydantic import ValidationError

from research_system.market_data.contracts import EvidenceGrade
from research_system.market_data.dimension_contracts import DEFAULT_DIMENSION_REGISTRY
from research_system.market_data.service import MarketDataServiceError
from research_system.market_data.service_inputs import ManualSnapshotInput
from tests.market_data.pit_fixtures import AS_OF, NOW, PUBLISHED, make_snapshot_payload


def ingest(request: dict[str, object]) -> ManualSnapshotInput:
    return ManualSnapshotInput.from_request(
        {
            "symbol": "600519.SH",
            "dimension_id": "0_basic",
            "as_of_date": AS_OF,
            "cutoff_at": NOW,
            "published_at": PUBLISHED,
            "status": "available",
            "reason": "verified",
            "payload": make_snapshot_payload("0_basic"),
            **request,
        },
        "operator",
        NOW,
    )


def test_evidence_is_copied_and_capped_before_ingestion() -> None:
    source = {
        "provider": "fixture",
        "source_url": "https://example.test/proof",
        "grade": "A",
        "is_manual": False,
        "immutable_proof": True,
        "metadata": {"tag": "original"},
    }
    manual = ingest({"evidence": [source]})
    record = manual.parse_ingest(
        symbol="600519.SH",
        market="CN_EQUITY",
        exchange_timezone="Asia/Shanghai",
        contract_version=DEFAULT_DIMENSION_REGISTRY.contract_version,
    )
    [proof] = record.evidence
    assert (proof.is_manual, proof.grade, proof.observed_at) == (
        True,
        EvidenceGrade.B,
        NOW,
    )
    assert proof.metadata == {
        "tag": "original",
        "entered_by": "operator",
        "manual_reason": "verified",
    }
    assert source["metadata"] == {"tag": "original"}
    assert source["grade"] == "A"
    assert record.field_sources == {"$": ["fixture"]}
    assert record.effective_at == PUBLISHED


@pytest.mark.parametrize(
    ("request_data", "error_code"),
    [
        (
            {"published_at": NOW + timedelta(seconds=1), "evidence": [False]},
            "manual_snapshot_future_leak",
        ),
        ({"evidence": [False]}, "manual_evidence_invalid"),
        (
            {"evidence": [{"published_at": NOW + timedelta(seconds=1)}]},
            "manual_snapshot_future_leak",
        ),
        ({"evidence": [{"published_at": "2026-08-20"}]}, "market_data_datetime_naive"),
    ],
)
def test_preflight_precedes_schema_validation(
    request_data: dict[str, object], error_code: str
) -> None:
    with pytest.raises(MarketDataServiceError) as error:
        ingest(request_data)
    assert error.value.code == error_code


def test_unproven_manual_evidence_keeps_its_own_validation_path() -> None:
    manual = ingest(
        {
            "evidence": [
                {"provider": "fixture", "source_url": "https://example.test/proof"}
            ]
        }
    )
    with pytest.raises(ValidationError) as error:
        manual.parse_ingest(
            symbol="600519.SH",
            market="CN_EQUITY",
            exchange_timezone="Asia/Shanghai",
            contract_version=DEFAULT_DIMENSION_REGISTRY.contract_version,
        )
    assert error.value.title == "EvidenceInput"
    assert "grade B evidence requires immutable_proof" in str(error.value)
