"""Holdings disclosures bind the selected instruments, dates and weights to each proof."""

from datetime import date

import pytest

from research_system.market_data.contracts import (
    EvidenceGrade,
    SnapshotStatus,
    canonical_hash,
)
from research_system.market_data.fund_holdings_adapter import (
    FundTopHoldingsSnapshotAdapter,
)
from tests.market_data.test_fund_holdings_foundation import (
    AS_OF,
    OBSERVED,
    direct_skill_output,
    feeder_skill_output,
)


@pytest.mark.parametrize("feeder", [True, False])
def test_each_disclosure_binds_the_normalized_holdings_in_rank_order(
    feeder: bool,
) -> None:
    raw = feeder_skill_output() if feeder else direct_skill_output()
    snapshot = FundTopHoldingsSnapshotAdapter().adapt(
        raw,
        fund_code="020464",
        as_of_date=AS_OF,
        observed_at=OBSERVED,
    )
    assert snapshot.status == SnapshotStatus.AVAILABLE
    assert len(snapshot.evidence) == (2 if feeder else 1)
    for item, proof in zip(snapshot.payload["lineage"], snapshot.evidence, strict=True):
        assert proof.grade == EvidenceGrade.A
        assert proof.metadata["source_id"] == item["source_id"]
        assert proof.metadata["normalized_holdings_binding_hash"] == canonical_hash(
            {
                "lineage": item,
                "holdings": snapshot.payload["holdings"],
            }
        )


def test_missing_target_source_retains_parent_leg_without_asserting_historical_proof() -> (
    None
):
    raw = feeder_skill_output()
    raw["source_refs"].pop()
    snapshot = FundTopHoldingsSnapshotAdapter().adapt(
        raw,
        fund_code="020464",
        as_of_date=AS_OF,
        observed_at=OBSERVED,
    )
    assert snapshot.status == SnapshotStatus.DATA_GAP
    assert snapshot.validation["semantic_errors"] == [
        "required_lineage_source_missing:fund_target_etf_holdings"
    ]
    assert [proof.grade for proof in snapshot.evidence] == [EvidenceGrade.C]
    assert snapshot.payload["lineage"][0]["role"] == "parent_target_allocation"
    assert not snapshot.query_manifest["selection"]["complete"]


def test_late_official_publication_is_bound_but_ineligible() -> None:
    raw = direct_skill_output(immutable_history=True)
    raw["source_refs"][0]["published_at"] = "2026-08-01T16:00:00Z"
    snapshot = FundTopHoldingsSnapshotAdapter().adapt(
        raw,
        fund_code="020464",
        as_of_date=date(2026, 8, 1),
        observed_at=OBSERVED,
    )
    assert snapshot.status == SnapshotStatus.DATA_GAP
    assert snapshot.validation["semantic_errors"] == [
        "lineage_published_after_cutoff:parent_holdings",
        "historical_pit_reconstruction_not_proven",
        "fund_holdings_not_visible_by_cutoff",
    ]
    assert snapshot.evidence[0].grade == EvidenceGrade.C
    assert snapshot.evidence[0].content_hash == raw["source_refs"][0]["content_hash"]


def test_first_seen_can_prove_immutable_history_when_explicit_timestamp_is_invalid() -> (
    None
):
    raw = direct_skill_output(immutable_history=True)
    ref = raw["source_refs"][0]
    ref["published_at"] = "unknown"
    ref["first_seen_at"] = "2026-07-21T05:00:00Z"
    snapshot = FundTopHoldingsSnapshotAdapter().adapt(
        raw,
        fund_code="020464",
        as_of_date=date(2026, 8, 1),
        observed_at=OBSERVED,
    )
    assert snapshot.status == SnapshotStatus.AVAILABLE
    assert (
        snapshot.payload["lineage"][0]["publication_time_basis"]
        == "immutable_first_seen_at"
    )
    assert snapshot.payload["availability_at"] == ref["first_seen_at"]
    assert snapshot.evidence[0].grade == EvidenceGrade.B
