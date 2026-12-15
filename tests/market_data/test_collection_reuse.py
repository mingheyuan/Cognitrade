"""Immutable disclosures must support a reuse decision for their own acquisition."""

from copy import deepcopy

import pytest

from research_system.adapters.vendors.chairman_disclosures import (
    POLICY as CHAIRMAN_POLICY,
)
from research_system.adapters.vendors.controller_pledge import POLICY
from research_system.market_data.collection_reuse import (
    can_reuse_empty,
    parse_governance_policies,
)
from research_system.market_data.contracts import canonical_hash
from research_system.market_data.historical import historical_provider_revision
from research_system.market_data.models import MarketDataSnapshot
from research_system.market_data.native_projection import EMPTY_INPUT_VERSION


@pytest.mark.parametrize("dimension", ["6_research", "6_fund_holders"])
def test_historical_zero_requires_current_revision_and_bound_envelope(
    dimension: str, caplog: pytest.LogCaptureFixture,
) -> None:
    payload = {"raw": {"source": "private response", "items": []}}
    marker = {"version": EMPTY_INPUT_VERSION, "payload": payload, "content_hash": canonical_hash(payload)}
    snapshot = MarketDataSnapshot(
        status="verified_empty", payload_json={},
        query_manifest_json={"native_empty_input": marker, "collection_outcome": "verified_empty"},
    )
    assert not can_reuse_empty(snapshot, dimension, True)
    snapshot.query_manifest_json["historical_provider_revision"] = historical_provider_revision(dimension)
    assert can_reuse_empty(snapshot, dimension, True)
    marker["content_hash"] = "different"
    manifest = deepcopy(snapshot.query_manifest_json)
    assert not can_reuse_empty(snapshot, dimension, True)
    assert snapshot.query_manifest_json == manifest
    assert "market.verified_empty_binding failed type=ValueError count=" in caplog.text
    assert "private response" not in caplog.text


def test_governance_checks_both_publication_sources_in_legacy_and_native_payloads() -> None:
    receipt = {"controller_pledge_coverage": {"policy": POLICY}}
    assert not parse_governance_policies(receipt)
    assert parse_governance_policies({"raw": {**receipt, "chairman_source_policy": CHAIRMAN_POLICY}})
    assert parse_governance_policies({**receipt, "chairman_turnover": "未变更"})
    assert not parse_governance_policies({"chairman_turnover": "未变更"})
