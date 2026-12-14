"""Read-only instrumentation must retain UZI's actual field-contract semantics."""

import ast
from pathlib import Path
from types import SimpleNamespace

import pytest

from research_system.runtime import event_store as otel


NATIVE_PIPELINE = (
    Path(__file__).resolve().parents[1]
    / "domain_packs/finance_ashare/vendor/uzi_3_9_2/scripts/lib/pipeline"
)


def native_specs():
    """Use the pinned declarations as the test oracle; never import fetchers."""
    tree = ast.parse((NATIVE_PIPELINE / "fetchers/registry.py").read_text())
    registry = next(
        node.value for node in tree.body
        if isinstance(node, ast.AnnAssign)
        and isinstance(node.target, ast.Name)
        and node.target.id == "FETCHER_REGISTRY"
    )
    return {
        ast.literal_eval(key): {
            kw.arg: ast.literal_eval(kw.value)
            for kw in value.keywords
            if kw.arg in {"required", "optional"}
        }
        for key, value in zip(registry.keys, registry.values)
    }


SPECS = native_specs()


@pytest.fixture
def observed(monkeypatch):
    events = []
    monkeypatch.setattr(otel, "telemetry_enabled", lambda: True)
    monkeypatch.setattr(
        otel, "telemetry_event",
        lambda name, *, attributes=None, body=None: events.append(
            (name, dict(attributes or {}))
        ),
    )
    return events


def observe(observed, payload, *, dimension="2_kline", attributes=None, field_sources=None, **kwargs):
    observed.clear()
    otel.observe_data_fields(
        payload=payload,
        field_sources=field_sources or {"$": "offline-provider"},
        attributes={"dimension": dimension, "availability": "available", **(attributes or {})},
        **kwargs,
    )
    rows = [attrs for name, attrs in observed if name == "data.field"]
    assert rows, "The fail-open projection must not silently drop all fields"
    assert all(row["field_contract_version"] == "3" for row in rows)
    return {row["field_path"]: row for row in rows}


def complete_data(dimension):
    spec = SPECS[dimension]
    return {key: 1 for key in spec["required"] + spec["optional"]}


def test_macro_insufficient_evidence_is_an_optional_gap_and_evidenced_neutral_is_present(observed):
    data = dict.fromkeys(SPECS["3_macro"]["optional"], "证据不足")
    data["commodity"] = "中性（大宗周期）"
    rows = observe(observed, {"_uzi_raw_result": {"data": data}}, dimension="3_macro")
    for key, value in data.items():
        field = rows[f"_uzi_raw_result.data.{key}"]
        if value == "证据不足":
            assert field["field_status"] == "optional_gap"
            assert field["optional_missing_count"] == field["native_gap_count"] == 1
            assert field["missing_count"] == 0
        else:
            assert field["field_status"] == "present"
            assert field["native_gap_count"] == 0
    assert sum(row["native_gap_count"] for row in rows.values()) == 4


@pytest.mark.parametrize("dimension", sorted(SPECS))
def test_all_22_native_specs_preserve_required_and_optional_distinction(observed, dimension):
    assert len(SPECS) == 22
    spec = SPECS[dimension]
    rows = observe(
        observed,
        {"_uzi_raw_result": {"data": {
            key: None for key in spec["required"] + spec["optional"]
        }}},
        dimension=dimension,
    )
    for key in spec["required"]:
        field = rows[f"_uzi_raw_result.data.{key}"]
        assert field["field_requirement"] == "required"
        assert field["contract_basis"] == "native_uzi"
        assert field["field_status"] == "required_gap"
        assert field["missing_count"] == 1
        assert field["optional_missing_count"] == 0
        assert field["native_gap_count"] == 1
    for key in spec["optional"]:
        field = rows[f"_uzi_raw_result.data.{key}"]
        assert field["field_requirement"] == "optional"
        assert field["contract_basis"] == "native_uzi"
        assert field["field_status"] == "optional_gap"
        assert field["missing_count"] == 0
        assert field["optional_missing_count"] == 1
        assert field["native_gap_count"] == 1


@pytest.mark.parametrize("value", [None, "", "  ", "—", "-", "n/a", "N/A", "无数据", "暂无", "null", "NaN", [], {}])
def test_native_empty_sentinels_remain_gaps_for_declared_fields(observed, value):
    data = complete_data("0_basic")
    data["price"] = value
    rows = observe(observed, {"raw": data}, dimension="0_basic")
    assert rows["raw.price"]["field_status"] == "required_gap"
    assert rows["raw.price"]["missing_count"] == 1
    assert rows["raw.price"]["native_gap_count"] == 1


@pytest.mark.parametrize("value", [0, False, "0"])
def test_native_zero_and_false_are_present_even_when_numeric_validation_is_stricter(observed, value):
    data = complete_data("0_basic")
    data["price"] = value
    rows = observe(observed, {"raw": data}, dimension="0_basic")
    assert rows["raw.price"]["field_status"] == "present"
    assert rows["raw.price"]["missing_count"] == 0


def test_missing_native_fields_are_synthesized_only_at_the_selected_native_root(observed):
    rows = observe(observed, {"raw": {"name": "Company"}}, dimension="0_basic")
    assert rows["raw.price"]["field_requirement"] == "required"
    assert rows["raw.price"]["missing_count"] == 1
    assert rows["raw.industry"]["field_requirement"] == "optional"
    assert rows["raw.industry"]["optional_missing_count"] == 1
    assert "price" not in rows
    assert "_uzi_raw_result.data.price" not in rows


def test_nonempty_optional_object_does_not_make_its_undeclared_children_native_gaps(observed):
    data = complete_data("1_financials")
    data["financial_health"] = {"metric": None, "other": 0}
    rows = observe(observed, {"raw": data}, dimension="1_financials")
    child = rows["raw.financial_health.metric"]
    assert child["field_requirement"] == "unknown"
    assert child["contract_basis"] == "none"
    assert child["field_status"] == "unknown_empty"
    assert child["unknown_empty_count"] == 1
    assert child["missing_count"] == child["optional_missing_count"] == child["native_gap_count"] == 0
    assert sum(row["native_gap_count"] for row in rows.values()) == 0


def test_uncontracted_fields_are_visible_without_inventing_optional_or_required_rules(observed):
    rows = observe(observed, {"raw": {**complete_data("2_kline"), "provider_extra": None}})
    extra = rows["raw.provider_extra"]
    assert extra["field_requirement"] == "unknown"
    assert extra["contract_basis"] == "none"
    assert extra["field_status"] == "unknown_empty"
    assert extra["missing_count"] == extra["optional_missing_count"] == 0
    assert extra["unknown_empty_count"] == 1


def test_heterogeneous_corporate_actions_do_not_require_other_event_source_fields(observed):
    rows = observe(observed, {
        "raw": complete_data("2_kline"),
        "corporate_actions": [
            {"date": "2026-01-01", "type": "dividend_or_distribution", "provider": "dividend", "source_fields": {"dividPayDate": ""}},
            {"date": "2026-01-02", "type": "adjustment_event", "provider": "factor"},
        ],
    }, required_fields=("corporate_actions",), row_requirements=(
        SimpleNamespace(path="corporate_actions", item_required_keys=("date", "type")),
    ))
    action_rows = [row for path, row in rows.items() if path.startswith("corporate_actions.")]
    assert action_rows
    assert all(row["missing_count"] == 0 for row in action_rows)
    assert all(row["native_gap_count"] == 0 for row in action_rows)
    assert rows["corporate_actions.*.source_fields.dividPayDate"]["field_requirement"] == "unknown"


def test_host_row_requirements_do_not_invent_native_child_gaps(observed):
    rows = observe(observed, {
        "raw": complete_data("2_kline"),
        "ohlcv": [{"date": "2026-01-01", "close": 12}, {"date": "2026-01-02"}],
    }, required_fields=("ohlcv",), row_requirements=(
        SimpleNamespace(path="ohlcv", item_required_keys=("date", "close")),
    ))
    close = rows["ohlcv.*.close"]
    assert close["field_requirement"] == "unknown"
    assert close["contract_basis"] == "none"
    assert close["missing_count"] == 0
    assert close["value_count"] == 1
    assert close["native_gap_count"] == 0


def test_non_uzi_registry_retains_its_explicit_row_requirements(observed):
    rows = observe(observed, {
        "ohlcv": [{"date": "2026-01-01", "close": 12}, {"date": "2026-01-02"}],
    }, dimension="custom_prices", required_fields=("ohlcv",), row_requirements=(
        SimpleNamespace(path="ohlcv", item_required_keys=("date", "close")),
    ))
    assert rows["ohlcv.*.close"]["contract_basis"] == "ingestion"
    assert rows["ohlcv.*.close"]["missing_count"] == 1


def test_known_price_evidence_error_and_adjustment_metadata_are_not_business_gaps(observed):
    rows = observe(observed, {"raw": {
        **complete_data("2_kline"),
        "price_evidence": {"provider_version": "baostock-price-evidence-v1", "status": "available", "error_reason": None},
        "history": {"adjust": "", "bars": [{"close": 12}]},
    }}, allowed_empty_fields={"raw.history.adjust": "empty_string_means_unadjusted"})
    error = rows["raw.price_evidence.error_reason"]
    assert error["field_requirement"] == "diagnostic"
    assert error["field_status"] == "diagnostic"
    assert error["missing_count"] == error["native_gap_count"] == 0
    adjustment = rows["raw.history.adjust"]
    assert adjustment["field_requirement"] == "metadata"
    assert adjustment["missing_count"] == adjustment["native_gap_count"] == 0
    assert adjustment["allowed_empty_count"] == 1


def test_verified_field_scoped_empty_proof_waives_host_required_gap(observed):
    rows = observe(observed, {
        "raw": complete_data("2_kline"), "corporate_actions": [],
    }, required_fields=("corporate_actions",), allowed_empty_fields={
        "corporate_actions": "successful_bounded_zero_query",
    })
    field = rows["corporate_actions"]
    assert field["field_requirement"] == "unknown"
    assert field["contract_basis"] == "none"
    assert field["field_status"] == "allowed_empty"
    assert field["allowed_empty_count"] == 1
    assert field["missing_count"] == 0


@pytest.mark.parametrize("dimension", sorted(SPECS))
def test_legacy_host_contract_cannot_add_required_fields_to_any_native_dimension(observed, dimension):
    rows = observe(observed, {"raw": complete_data(dimension)}, dimension=dimension,
                   required_fields=("denominators", "query_status", "tam", "northbound"))
    assert all(row["contract_basis"] != "ingestion" for row in rows.values())
    assert sum(row["missing_count"] for row in rows.values()) == 0
    assert "denominators" not in rows


def test_host_requirement_or_empty_override_cannot_rewrite_native_optional_gap(observed):
    data = complete_data("2_kline")
    data["ma20"] = None
    rows = observe(observed, {"raw": data}, required_fields=("raw.ma20",),
                   allowed_empty_fields={"raw.ma20": "host_override_must_not_rewrite_native_semantics"})
    field = rows["raw.ma20"]
    assert field["field_requirement"] == "optional"
    assert field["contract_basis"] == "native_uzi"
    assert field["field_status"] == "optional_gap"
    assert field["missing_count"] == 0
    assert field["optional_missing_count"] == field["native_gap_count"] == 1
    assert field["allowed_empty_count"] == 0


def test_normalized_empty_indicator_placeholder_is_not_a_native_required_field(observed):
    rows = observe(observed, {"raw": complete_data("2_kline"), "indicators": {}})
    field = rows["indicators"]
    assert field["field_requirement"] == "unknown"
    assert field["field_status"] == "unknown_empty"
    assert field["missing_count"] == field["native_gap_count"] == 0


def test_exact_wildcard_field_provenance_wins_over_its_collection_binding(observed):
    rows = observe(observed, {
        "raw": complete_data("2_kline"), "ohlcv": [{"close": 12}, {"close": 13}],
    }, field_sources={"$": "snapshot-source", "ohlcv": "source-A", "ohlcv.*.close": "source-B"})
    close = rows["ohlcv.*.close"]
    assert close["provider"] == "source-B"
    assert close["source_binding"] == "ohlcv.*.close"
    assert close["source_scope"] == "field"
    assert close["value_count"] == 2


def test_time_series_observation_does_not_invent_missing_native_dimension_fields(observed):
    rows = observe(observed, {"_series_points": [{"close": 12}, {"close": None}]},
                   attributes={"series_key": "daily_price"})
    assert set(rows) == {"_series_points.*.close"}
    close = rows["_series_points.*.close"]
    assert close["field_requirement"] == "unknown"
    assert close["contract_basis"] == "none"
    assert close["native_gap_count"] == close["missing_count"] == 0
    assert close["unknown_empty_count"] == 1


def test_recovered_native_raw_values_take_precedence_without_counting_envelope_gaps_twice(observed):
    original = complete_data("0_basic")
    original["price"] = None
    recovered = {**original, "price": 12}
    rows = observe(observed, {"raw": recovered, "_uzi_raw_result": {"data": original}}, dimension="0_basic")
    assert rows["raw.price"]["contract_basis"] == "native_uzi"
    assert rows["raw.price"]["field_status"] == "present"
    assert rows["_uzi_raw_result.data.price"]["contract_basis"] == "none"
    assert sum(row["native_gap_count"] for row in rows.values()) == 0
