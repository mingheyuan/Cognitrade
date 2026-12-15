"""A fund's historical evidence is tied to the official document and selected rows."""

from datetime import date
from unittest.mock import patch

import pytest

from research_system.market_data import fund_holdings_contracts
from research_system.market_data.contracts import SnapshotIngestInput
from research_system.market_data.fund_holdings_adapter import (
    FundTopHoldingsSnapshotAdapter,
)
from research_system.market_data.fund_holdings_contracts import (
    FundHoldingsSemanticError,
    validate_fund_top_holdings_ingest,
    validate_persisted_fund_top_holdings,
)
from research_system.market_data.models import MarketDataEvidence, MarketDataSnapshot
from tests.market_data.test_fund_holdings_foundation import (
    OBSERVED,
    direct_skill_output,
)


def historical_snapshot() -> SnapshotIngestInput:
    return FundTopHoldingsSnapshotAdapter().adapt(
        direct_skill_output(immutable_history=True),
        fund_code="020464",
        as_of_date=date(2026, 8, 1),
        observed_at=OBSERVED,
    )


def persisted_pair(
    ingest: SnapshotIngestInput,
) -> tuple[MarketDataSnapshot, MarketDataEvidence]:
    snapshot = MarketDataSnapshot(
        symbol=ingest.symbol,
        market=ingest.market,
        dimension=ingest.dimension,
        exchange_timezone=ingest.exchange_timezone,
        contract_version=ingest.contract_version,
        as_of_date=ingest.as_of_date,
        status=ingest.status.value,
        payload_json=ingest.payload,
        query_manifest_json=ingest.query_manifest,
        effective_at=ingest.effective_at.replace(tzinfo=None),
        published_at=ingest.published_at.replace(tzinfo=None),
    )
    proof = ingest.evidence[0]
    evidence = MarketDataEvidence(
        source_url=proof.source_url,
        content_ref=proof.content_ref,
        content_hash=proof.content_hash,
        grade=proof.grade.value,
        immutable_proof=proof.immutable_proof,
        metadata_json=proof.metadata,
        published_at=proof.published_at.replace(tzinfo=None),
    )
    return snapshot, evidence


def test_typed_evidence_and_exported_mappings_have_the_same_binding() -> None:
    ingest = historical_snapshot()
    snapshot, evidence = persisted_pair(ingest)
    with patch.object(
        fund_holdings_contracts, "_row_value", side_effect=AssertionError
    ):
        model = validate_fund_top_holdings_ingest(ingest)
        assert (
            validate_persisted_fund_top_holdings(snapshot, evidence=[evidence]) == model
        )
    raw = ingest.model_dump(mode="json")
    assert validate_persisted_fund_top_holdings(raw, evidence=raw["evidence"]) == model


@pytest.mark.parametrize(
    "tamper", ["hash", "ref", "url", "paths", "binding", "publication", "immutable"]
)
def test_historical_orm_row_rejects_mismatched_proof(tamper: str) -> None:
    ingest = historical_snapshot()
    snapshot, proof = persisted_pair(ingest)
    if tamper == "hash":
        proof.content_hash = "b" * 64
    elif tamper == "ref":
        proof.content_ref = None
    elif tamper == "url":
        proof.source_url = None
    elif tamper == "paths":
        proof.metadata_json = {**proof.metadata_json, "field_paths": ["holdings"]}
    elif tamper == "binding":
        proof.metadata_json = {
            **proof.metadata_json,
            "normalized_holdings_binding_hash": "c" * 64,
        }
    elif tamper == "publication":
        proof.published_at = OBSERVED
    else:
        proof.immutable_proof = False
    with pytest.raises(
        FundHoldingsSemanticError, match="lacks eligible immutable field evidence"
    ):
        validate_persisted_fund_top_holdings(snapshot, evidence=[proof])
    assert (
        validate_persisted_fund_top_holdings(
            snapshot, evidence=[proof, *ingest.evidence]
        ).fund_code
        == "020464"
    )


def test_invalid_manifest_preserves_error_order_before_missing_proof() -> None:
    snapshot, _ = persisted_pair(historical_snapshot())
    snapshot.query_manifest_json = {"coverage": [], "selection": None}
    with pytest.raises(FundHoldingsSemanticError) as caught:
        validate_persisted_fund_top_holdings(snapshot, evidence=[])
    assert caught.value.errors[:5] == (
        "query manifest lacks the strict latest-disclosure selection rule",
        "query manifest holding_source does not match payload",
        "query manifest candidate selection is not complete",
        "query manifest selection cutoff does not match payload",
        "query manifest selected sources do not match payload lineage",
    )
    assert caught.value.errors[5].endswith("has no bound evidence")
