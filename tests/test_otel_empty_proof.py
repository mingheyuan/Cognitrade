"""Telemetry may excuse empty fields only with the ingestion contract's proof."""

from copy import deepcopy
from types import SimpleNamespace

import pytest

from research_system.market_data import ingestion
from research_system.market_data.contracts import canonical_hash
from research_system.market_data.dimension_contracts import DEFAULT_DIMENSION_REGISTRY, registry_for_contract_version
from research_system.market_data.native_projection import EMPTY_INPUT_VERSION

LEGACY_REGISTRY = registry_for_contract_version("uzi-3.9.4-b3665e8-v1")


def _snapshot(*, payload=None, manifest=None, status="available"):
    return SimpleNamespace(
        id="snapshot-1", content_hash="fixed-hash", symbol="002371.SZ",
        dimension="2_kline", as_of_date="2026-09-30", status=status,
        origin="provider", collection_task_id="task-1", source_version="recorded",
        contract_version="stored-contract-version", validation_json={},
        payload_json=payload if payload is not None else {
            "ohlcv": [], "corporate_actions": [], "adjustment_factors": [],
            "raw": {"corporate_actions": []},
        },
        field_sources_json={"$": "fixture-source"},
        query_manifest_json=manifest or {},
    )


def _zero_proof():
    return {
        "query_window": {"start": "2025-09-30", "end": "2026-09-30"},
        "required_sources": ["fixture-source"],
        "sources": [{"source": "fixture-source", "status": "success", "result_count": 0}],
        "result_count": 0,
    }


@pytest.fixture
def observed(monkeypatch):
    calls = []
    monkeypatch.setattr(ingestion, "telemetry_enabled", lambda: True)
    monkeypatch.setattr(ingestion, "observe_data_fields", lambda **kwargs: calls.append(kwargs))
    return calls


def test_proven_zero_applies_only_to_exact_contract_field_without_mutating_snapshot(observed):
    snapshot = _snapshot(manifest={"field_queries": {"corporate_actions": _zero_proof()}})
    before = deepcopy(vars(snapshot))

    ingestion.observe_snapshot(snapshot, registry=LEGACY_REGISTRY)

    assert len(observed) == 1
    assert observed[0]["allowed_empty_fields"] == {"corporate_actions": "ingestion_query_proof"}
    assert observed[0]["attributes"]["ingestion_contract_version"] == "stored-contract-version"
    assert vars(snapshot) == before


def test_native_contract_does_not_add_corporate_action_requirement_or_empty_override(observed):
    snapshot = _snapshot(manifest={"field_queries": {"corporate_actions": _zero_proof()}})
    before = deepcopy(vars(snapshot))
    ingestion.observe_snapshot(snapshot)
    assert observed[0]["required_fields"] == ()
    assert observed[0]["row_requirements"] == ()
    assert observed[0]["allowed_empty_fields"] == {}
    assert vars(snapshot) == before


@pytest.mark.parametrize("bad_proof", [
    {},
    {**_zero_proof(), "query_window": {"start": "invalid", "end": "2026-09-30"}},
    {**_zero_proof(), "sources": []},
    {**_zero_proof(), "sources": [{"source": "fixture-source", "status": "timeout", "result_count": 0}]},
    {**_zero_proof(), "sources": [{"source": "fixture-source", "status": "success", "result_count": 1}]},
    {**_zero_proof(), "result_count": 1},
    {"not_applicable": True, "market": "CN_EQUITY", "reason": "no events", "contract_rule": "unsupported"},
])
def test_invalid_or_incomplete_proof_does_not_excuse_required_empty_field(observed, bad_proof):
    ingestion.observe_snapshot(_snapshot(manifest={"field_queries": {"corporate_actions": bad_proof}}), registry=LEGACY_REGISTRY)
    assert observed[0]["allowed_empty_fields"] == {}


@pytest.mark.parametrize("payload", [{}, {"corporate_actions": None}, {"corporate_actions": ""}])
def test_query_proof_does_not_turn_absent_or_scalar_null_into_empty_collection(observed, payload):
    ingestion.observe_snapshot(_snapshot(payload=payload, manifest={
        "field_queries": {"corporate_actions": _zero_proof()},
    }), registry=LEGACY_REGISTRY)
    assert observed[0]["allowed_empty_fields"] == {}


def test_snapshot_verified_empty_status_is_not_blanket_field_permission(observed):
    ingestion.observe_snapshot(_snapshot(status="verified_empty"))
    assert observed[0]["allowed_empty_fields"] == {}


def test_hash_bound_native_empty_input_is_observed_without_synthetic_normalized_gaps(observed):
    native = {
        "raw": {"lhb_count_30d": 0, "lhb_records": []},
        "_uzi_raw_result": {"data": {"lhb_count_30d": 0, "lhb_records": []}, "error": None},
    }
    snapshot = _snapshot(payload={}, status="verified_empty", manifest={
        "collection_outcome": "verified_empty",
        "native_empty_input": {"version": EMPTY_INPUT_VERSION, "payload": native,
                               "content_hash": canonical_hash(native)},
    })
    snapshot.dimension = "16_lhb"
    before = deepcopy(vars(snapshot))

    ingestion.observe_snapshot(snapshot)

    assert observed[0]["payload"] == native
    assert observed[0]["attributes"]["observation_payload"] == "retained_native_empty"
    assert observed[0]["required_fields"] == ()
    assert observed[0]["row_requirements"] == ()
    assert observed[0]["allowed_empty_fields"] == {}
    assert vars(snapshot) == before


def test_native_empty_input_with_invalid_hash_is_not_trusted(observed):
    snapshot = _snapshot(payload={}, status="verified_empty", manifest={
        "collection_outcome": "verified_empty",
        "native_empty_input": {"version": EMPTY_INPUT_VERSION, "payload": {"raw": {"count": 0}},
                               "content_hash": "unbound-input"},
    })
    ingestion.observe_snapshot(snapshot)
    assert observed == []


def test_contract_version_falls_back_to_registry_and_legacy_test_doubles_remain_observable(observed):
    snapshot = _snapshot()
    del snapshot.contract_version
    ingestion.observe_snapshot(snapshot)
    assert observed[-1]["attributes"]["ingestion_contract_version"] == DEFAULT_DIMENSION_REGISTRY.contract_version

    registry = SimpleNamespace(get=lambda _: SimpleNamespace(required_fields=("ohlcv",), field_value_requirements=()))
    ingestion.observe_snapshot(snapshot, registry=registry)
    assert observed[-1]["attributes"]["ingestion_contract_version"] is None
    assert observed[-1]["allowed_empty_fields"] == {}
