"""Default acquisition semantics must agree with the pinned UZI validator.

The oracle executes the original, unchanged schema/validator files in an
isolated package. It never imports fetchers or contacts a provider.
"""

from __future__ import annotations

import ast
from contextlib import contextmanager
from copy import deepcopy
import importlib.util
from pathlib import Path
import sys
from types import ModuleType, SimpleNamespace

import pytest

from research_system.market_data.contracts import (
    CONTRACT_VERSION,
    LEGACY_UZI_CONTRACT_VERSIONS,
    SnapshotStatus,
    is_supported_uzi_contract_version,
)
from research_system.market_data.dimension_contracts import (
    DEFAULT_DIMENSION_REGISTRY,
    registry_for_contract_version,
)
from research_system.market_data.fund_holdings_contracts import (
    FUND_HOLDINGS_CONTRACT_VERSION,
    FUND_TOP_HOLDINGS_COUNT,
    FUND_TOP_HOLDINGS_DIMENSION,
    FUND_TOP_HOLDINGS_REGISTRY,
)
from research_system.market_data.ingestion import validate_snapshot_contract_payload
from research_system.market_data.native_field_contracts import (
    native_contract_data,
    native_field_contracts,
    native_field_quality,
)
from research_system.market_data.native_projection import project_native_result


_PIPELINE = (
    Path(__file__).resolve().parents[2]
    / "domain_packs/finance_ashare/vendor/uzi_3_9_2/scripts/lib/pipeline"
)


def _declared_specs():
    tree = ast.parse((_PIPELINE / "fetchers/registry.py").read_text())
    declaration = next(
        item.value
        for item in tree.body
        if isinstance(item, ast.AnnAssign)
        and isinstance(item.target, ast.Name)
        and item.target.id == "FETCHER_REGISTRY"
    )
    return {
        ast.literal_eval(key): {
            keyword.arg: ast.literal_eval(keyword.value)
            for keyword in call.keywords
            if keyword.arg in {"required", "optional"}
        }
        for key, call in zip(declaration.keys, declaration.values)
    }


SPECS = _declared_specs()


@contextmanager
def _native_oracle_context():
    package_name = "_cognitrade_native_contract_test_oracle"
    package = ModuleType(package_name)
    package.__path__ = [str(_PIPELINE)]
    sys.modules[package_name] = package
    modules = {}
    try:
        for name in ("schema", "validators"):
            full_name = f"{package_name}.{name}"
            spec = importlib.util.spec_from_file_location(
                full_name, _PIPELINE / f"{name}.py"
            )
            module = importlib.util.module_from_spec(spec)
            sys.modules[full_name] = module
            spec.loader.exec_module(module)
            modules[name] = module

        def validate(dimension, data):
            declared = SPECS[dimension]
            schema = modules["schema"]
            result = schema.DimResult(dim_key=dimension, data=deepcopy(data))
            fetcher = schema.FetcherSpec(
                dim_key=dimension,
                required_fields=declared["required"],
                optional_fields=declared["optional"],
            )
            return modules["validators"].validate_result(result, fetcher)

        yield validate
    finally:
        for name in ("validators", "schema"):
            sys.modules.pop(f"{package_name}.{name}", None)
        sys.modules.pop(package_name, None)


@pytest.fixture(scope="module")
def native_oracle():
    with _native_oracle_context() as validate:
        yield validate


def native_validation_result(dimension, data):
    """Reusable native oracle for the existing unittest acquisition suites."""
    with _native_oracle_context() as validate:
        return validate(dimension, data)


def _complete_data(dimension):
    spec = SPECS[dimension]
    return {key: 1 for key in [*spec["required"], *spec["optional"]]}


def _errors(dimension, payload, *, status=SnapshotStatus.AVAILABLE):
    return validate_snapshot_contract_payload(
        status=status,
        payload=payload,
        query_manifest={},
        field_sources={"$": "offline.fixture"},
        contract=DEFAULT_DIMENSION_REGISTRY.get(dimension),
    )


def test_default_registry_exposes_exactly_the_native_four_and_107_declarations():
    specs, _sentinels, _version = native_field_contracts()
    assert len(SPECS) == len(DEFAULT_DIMENSION_REGISTRY) == 22
    assert sum(len(spec["required"]) for spec in SPECS.values()) == 4
    assert sum(len(spec["optional"]) for spec in SPECS.values()) == 107
    assert {key for key, value in SPECS.items() if value["required"]} == {
        "0_basic", "1_financials"
    }
    for dimension, spec in SPECS.items():
        contract = DEFAULT_DIMENSION_REGISTRY.get(dimension)
        assert contract.field_contract_basis == "native_uzi"
        assert contract.required_fields == tuple(spec["required"])
        assert contract.optional_fields == tuple(spec["optional"])
        assert list(specs[dimension]["required"]) == spec["required"]
        assert list(specs[dimension]["optional"]) == spec["optional"]
        # Fetcher lookback limits must not become new ingestion minimums.
        assert contract.item_count_requirements == ()
        assert contract.item_status_requirements == ()
        assert contract.history_span_requirements == ()
        assert contract.coverage_value_requirements == ()
        assert contract.field_query_requirements == ()
        assert contract.field_value_requirements == ()


@pytest.mark.parametrize("dimension", sorted(SPECS))
@pytest.mark.parametrize(
    "case",
    ["complete", "absent", "zero", "false", "none", "sentinel", "whitespace",
     "empty_list", "empty_object", "undeclared", "diagnostics", "nonempty_children"],
)
def test_quality_and_gaps_match_unmodified_native_validator(native_oracle, dimension, case):
    data = _complete_data(dimension)
    replacements = {
        "zero": 0, "false": False, "none": None, "sentinel": "—",
        "whitespace": "  ", "empty_list": [], "empty_object": {},
        "nonempty_children": {"uncontracted_empty_child": None},
    }
    if case in replacements:
        data = {key: deepcopy(replacements[case]) for key in data}
    elif case == "absent":
        data = {}
    elif case == "undeclared":
        data["provider_extra"] = {"null_child": None}
    elif case == "diagnostics":
        data = {"error": "offline provider failure", "_timeout": True}
    original = deepcopy(data)
    expected = native_oracle(dimension, data)
    actual = native_field_quality(dimension, {"raw": data})
    assert actual["quality"] == expected.quality.value
    assert list(actual["missing_required"]) + list(actual["missing_optional"]) == expected.data_gaps
    assert data == original
    if case in {"absent", "diagnostics"}:
        assert actual["quality"] != "full"
        assert set(expected.data_gaps) == set(_complete_data(dimension))


@pytest.mark.parametrize("dimension", sorted(SPECS))
@pytest.mark.parametrize("layout", ["raw", "envelope", "bare"])
def test_complete_native_data_passes_without_normalized_fields_or_host_query_proof(dimension, layout):
    data = _complete_data(dimension)
    payload = (
        {"raw": data} if layout == "raw"
        else {"_uzi_raw_result": {"data": data}} if layout == "envelope"
        else data
    )
    assert _errors(dimension, payload) == []
    assert native_field_quality(dimension, payload)["quality"] == "full"


@pytest.mark.parametrize(
    "dimension, field", [("0_basic", "name"), ("0_basic", "price"),
                         ("1_financials", "roe"), ("1_financials", "net_margin")],
)
@pytest.mark.parametrize("value", [None, "", "—", [], {}])
def test_each_native_required_gap_remains_an_error(dimension, field, value):
    data = _complete_data(dimension)
    data[field] = value
    errors = _errors(dimension, {"raw": data})
    assert errors
    assert any(field in error for error in errors)


@pytest.mark.parametrize("value", [0, False, "0"])
def test_native_zero_false_and_string_zero_are_not_rejected_by_old_price_shape_rule(value):
    data = _complete_data("0_basic")
    data["price"] = value
    assert _errors("0_basic", {"raw": data}) == []


@pytest.mark.parametrize(
    "dimension,field", [("12_capital_flow", "northbound"),
                        ("7_industry", "tam"), ("7_industry", "penetration")],
)
def test_shared_names_are_still_native_optional_gaps_not_dropped(dimension, field):
    data = _complete_data(dimension)
    del data[field]
    quality = native_field_quality(dimension, {"raw": data})
    assert quality["quality"] == "partial"
    assert list(quality["missing_required"]) == []
    assert list(quality["missing_optional"]) == [field]
    assert _errors(dimension, {"raw": data}) == []


def test_selected_native_data_preserves_recovered_raw_then_envelope_then_bare_precedence():
    recovered = {"name": "recovered", "price": 1}
    envelope = {"name": "upstream", "price": None}
    payload = {"raw": recovered, "_uzi_raw_result": {"data": envelope}, "price": 99}
    prefix, data = native_contract_data(payload)
    assert prefix == "raw." and data == recovered
    assert native_field_quality("0_basic", payload)["missing_required"] == []
    payload["raw"] = {}
    prefix, data = native_contract_data(payload)
    assert prefix == "_uzi_raw_result.data." and data == envelope
    assert list(native_field_quality("0_basic", payload)["missing_required"]) == ["price"]
    # A normalized price must not fabricate a missing native result.
    assert payload["_uzi_raw_result"]["data"]["price"] is None


def test_real_provider_error_envelope_is_not_upgraded_when_extra_host_requirements_are_removed():
    snapshot = SimpleNamespace(
        dimension="18_trap", status="data_gap", source_version="offline.fixture",
        payload_json={"raw": {}, "_uzi_raw_result": {
            "data": {}, "source": "offline.fixture", "error": "provider failed",
            "_timeout": True,
            "_pipeline": {"quality": "error", "error": "provider failed"},
        }},
        query_manifest_json={"native_quality_status": "error", "collection_outcome": "retryable_failure"},
        validation_json={},
    )
    result = project_native_result(snapshot)
    assert result["data"] == {}
    assert result["error"] == "provider failed"
    assert result["_timeout"] is True
    assert result["_pipeline"]["quality"] == "error"


def test_old_contract_versions_remain_readable_with_their_original_rules():
    previous = "uzi-3.9.4-b3665e8-v1"
    assert CONTRACT_VERSION != previous
    assert previous in LEGACY_UZI_CONTRACT_VERSIONS
    for version in LEGACY_UZI_CONTRACT_VERSIONS:
        assert is_supported_uzi_contract_version(version)
        old_registry = registry_for_contract_version(version)
        assert old_registry.contract_version == version
        assert "denominators" in old_registry.get("10_valuation").required_fields
        assert "nav_history" in old_registry.get("6_fund_holders").required_fields
    assert registry_for_contract_version(CONTRACT_VERSION) is DEFAULT_DIMENSION_REGISTRY


def test_separate_fund_top_holdings_contract_keeps_its_own_count_and_shape_rules():
    contract = FUND_TOP_HOLDINGS_REGISTRY.get(FUND_TOP_HOLDINGS_DIMENSION)
    assert FUND_TOP_HOLDINGS_REGISTRY.contract_version == FUND_HOLDINGS_CONTRACT_VERSION
    assert contract.field_contract_basis == "ingestion"
    assert "holdings" in contract.required_fields
    assert any(rule.path == "holdings" and rule.exact == FUND_TOP_HOLDINGS_COUNT
               for rule in contract.item_count_requirements)
    assert contract.field_value_requirements
    errors = validate_snapshot_contract_payload(
        status=SnapshotStatus.AVAILABLE, payload={"holdings": []},
        query_manifest={}, field_sources={"$": "offline.fixture"}, contract=contract,
    )
    assert errors
    assert any("holdings" in error for error in errors)


@pytest.mark.parametrize("dimension", sorted(SPECS))
@pytest.mark.parametrize("case", ["complete", "empty", "false", "native_nonempty_sentinel", "diagnostic_only"])
def test_collector_quality_matches_native_oracle_without_extra_host_gates(native_oracle, dimension, case):
    from domain_packs.finance_ashare.tools import snapshot_collector as collector

    snapshot_type = next(key for key, value in collector._UZI_FETCHER_BY_SNAPSHOT_TYPE.items()
                         if value == dimension)
    data = _complete_data(dimension)
    if case == "empty":
        data = {}
    elif case == "false":
        data = {key: False for key in data}
    elif case == "native_nonempty_sentinel":
        # The old host emptiness helper rejected these; the native validator
        # deliberately does not declare either spelling an empty sentinel.
        data = {key: "--" for key in data}
    elif case == "diagnostic_only":
        data = {"_note": "No business fields available"}
    expected = native_oracle(dimension, data)
    expected_status = {"full": "available", "partial": "degraded", "missing": "data_gap"}[expected.quality.value]
    snapshot = {
        "snapshot_type": snapshot_type,
        "quality_status": "data_gap",
        "degraded": True,
        "missing_fields": ["host.only.requirement"],
        "degrade_reasons": ["capital_flow_target_observation_missing"],
        "facts": {"availability": "data_gap", "_uzi_raw_result": {"data": deepcopy(data)}},
    }
    original = deepcopy(snapshot)
    for function in (collector._apply_dimension_quality_contract, collector._normalize_snapshot_quality):
        result = function(snapshot)
        assert result["quality_status"] == expected_status
        assert result["native_quality_status"] == expected.quality.value
        assert result["missing_fields"] == expected.data_gaps
        assert "capital_flow_target_observation_missing" not in result["degrade_reasons"]
        assert result["facts"]["_uzi_raw_result"] == original["facts"]["_uzi_raw_result"]
    assert snapshot == original
    floor, gaps, _reasons = collector._uzi_pipeline_quality_floor(
        snapshot_type=snapshot_type, symbol="002371.SZ", data=data,
        pipeline_meta={}, error="",
    )
    assert floor == expected_status
    assert gaps == expected.data_gaps


@pytest.mark.parametrize("failure", ["pipeline_error", "envelope_error", "timeout", "transport_missing"])
def test_collector_preserves_actual_source_failure_even_when_declared_native_fields_are_present(failure):
    from domain_packs.finance_ashare.tools import snapshot_collector as collector

    envelope = {"data": _complete_data("0_basic")}
    snapshot = {"snapshot_type": "market", "quality_status": "available",
                "facts": {"_uzi_raw_result": envelope}}
    if failure == "pipeline_error":
        envelope["_pipeline"] = {"quality": "error", "data_gaps": ["upstream_original_gap"]}
    elif failure == "envelope_error":
        envelope["error"] = "actual provider error"
    elif failure == "timeout":
        envelope["_timeout"] = True
    else:
        snapshot["facts"] = {}
        snapshot["degrade_reasons"] = ["uzi_pipeline_error"]
        snapshot["degrade_reason"] = "0_basic_missing_from_pipeline_collection"
    result = collector._normalize_snapshot_quality(snapshot)
    assert result["quality_status"] == "data_gap"
    assert result["native_quality_status"] == "error"
    assert "uzi_pipeline_error" in result["degrade_reasons"]


def test_collector_keeps_historical_unavailability_separate_from_native_optional_partial():
    from domain_packs.finance_ashare.tools import snapshot_collector as collector

    snapshot = {"snapshot_type": "macro", "quality_status": "data_gap",
                "missing_fields": ["observations"], "facts": {
        "availability": "historically_unavailable", "excluded_from_scoring": True,
        "message": "No date-correct source observation",
    }}
    result = collector._normalize_snapshot_quality(snapshot)
    assert result["quality_status"] == "data_gap"
    assert result["native_quality_status"] == "partial"
    assert result["missing_fields"] == SPECS["3_macro"]["optional"]
    assert result["facts"]["availability"] == "historically_unavailable"
    assert result["facts"]["excluded_from_scoring"] is True
    assert collector._normalize_snapshot_quality(result)["quality_status"] == "data_gap"


def test_native_partial_with_pipeline_error_diagnostic_does_not_become_source_error():
    from domain_packs.finance_ashare.tools import snapshot_collector as collector

    result = collector._normalize_snapshot_quality({
        "snapshot_type": "market", "quality_status": "degraded", "facts": {
            "_uzi_raw_result": {"data": {"name": "fixture"}, "_pipeline": {
                "quality": "partial", "error": "some optional source failed",
            }},
        },
    })
    assert result["quality_status"] == "degraded"
    assert result["native_quality_status"] == "partial"
    assert "uzi_pipeline_error" not in result["degrade_reasons"]


@pytest.mark.parametrize("native_price", [None, "", " ", "—", "-", "n/a", "N/A", "无数据", "暂无", "null", "NaN", [], {}])
def test_collector_and_adapter_fill_the_same_native_empty_value_from_real_recovery(native_price):
    from datetime import date
    from domain_packs.finance_ashare.tools import snapshot_collector as collector
    from research_system.market_data.uzi_adapter import UziSnapshotAdapter

    data = _complete_data("0_basic")
    data["price"] = native_price
    snapshot = {
        "snapshot_type": "market", "quality_status": "available",
        "retrieved_at": "2026-09-24T07:00:00Z", "source": {"provider_id": "offline.fixture"},
        "facts": {"price": 100, "_uzi_raw_result": {"data": data}},
    }
    original = deepcopy(snapshot)
    collected = collector._apply_dimension_quality_contract(snapshot)
    ingest = UziSnapshotAdapter().adapt(
        collected, symbol="002371.SZ", market="CN_EQUITY",
        exchange_timezone="Asia/Shanghai", as_of_date=date(2026, 9, 24),
    )
    assert collected["native_quality_status"] == "full"
    assert ingest.query_manifest["native_quality_status"] == "full"
    assert ingest.payload["raw"]["price"] == 100
    assert ingest.payload["_uzi_raw_result"]["data"]["price"] == native_price
    assert snapshot == original


@pytest.mark.parametrize("native_price", [0, False, "0", "--"])
def test_collector_and_adapter_keep_native_nonempty_values_instead_of_replacing_them(native_price):
    from datetime import date
    from domain_packs.finance_ashare.tools import snapshot_collector as collector
    from research_system.market_data.uzi_adapter import UziSnapshotAdapter

    data = _complete_data("0_basic")
    data["price"] = native_price
    snapshot = {
        "snapshot_type": "market", "quality_status": "available",
        "retrieved_at": "2026-09-24T07:00:00Z", "source": {"provider_id": "offline.fixture"},
        "facts": {"price": 100, "_uzi_raw_result": {"data": data}},
    }
    collected = collector._apply_dimension_quality_contract(snapshot)
    ingest = UziSnapshotAdapter().adapt(
        collected, symbol="002371.SZ", market="CN_EQUITY",
        exchange_timezone="Asia/Shanghai", as_of_date=date(2026, 9, 24),
    )
    assert collected["native_quality_status"] == "full"
    assert ingest.query_manifest["native_quality_status"] == "full"
    assert ingest.payload["raw"]["price"] == native_price
    assert type(ingest.payload["raw"]["price"]) is type(native_price)
