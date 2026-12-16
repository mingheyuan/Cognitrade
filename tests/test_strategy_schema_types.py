from __future__ import annotations

import json
from decimal import Decimal

import pytest
from pydantic import ValidationError

from research_system.strategies.contracts import (
    StrategyDocumentV1,
    StrategyDocumentV2,
    canonical_strategy_json,
    factor_conditions_template_document,
    is_report_conditions,
    parse_strategy_document,
    report_conditions_template_document,
    strategy_content_hash,
    system_template_document,
)


def test_legacy_documents_without_metadata_keep_the_original_hash() -> None:
    original = system_template_document()
    document = original.model_dump(mode="json")
    del document["metadata"]["schema_version"]
    validated = parse_strategy_document(document)
    assert isinstance(validated, StrategyDocumentV1)
    assert not is_report_conditions(validated)
    assert strategy_content_hash(document) == strategy_content_hash(original)
    assert "schema_version" not in document["metadata"]


def test_version_dispatch_keeps_the_published_schema_constants() -> None:
    first = StrategyDocumentV1.model_json_schema()
    second = StrategyDocumentV2.model_json_schema()
    assert (
        first["$defs"]["StrategyMetadata"]["properties"]["schema_version"]["const"]
        == "1"
    )
    assert (
        second["$defs"]["StrategyMetadataV2"]["properties"]["schema_version"]["const"]
        == "2"
    )
    assert (
        second["$defs"]["ReportConditionRules"]["properties"]["entry_fraction"]["const"]
        == 0.5
    )


def test_v2_fraction_accepts_decimal_and_keeps_optional_entry_out_of_hash() -> None:
    original = report_conditions_template_document()
    raw = original.model_dump(mode="json")
    raw["report_signal"]["entry_fraction"] = Decimal("0.50")
    parsed = parse_strategy_document(raw)
    assert isinstance(parsed, StrategyDocumentV2)
    assert is_report_conditions(parsed)
    assert parsed.report_signal.entry_fraction == 0.5
    assert (
        "factor_entry"
        not in json.loads(canonical_strategy_json(parsed))["report_signal"]
    )
    assert strategy_content_hash(parsed) == strategy_content_hash(original)
    assert raw["report_signal"]["factor_entry"] is None


@pytest.mark.parametrize("fraction", ["0.5", True, 0.51, None])
def test_entry_fraction_rejects_coercion_at_original_path(fraction: object) -> None:
    with pytest.raises(ValidationError) as err:
        parse_strategy_document(
            {
                "metadata": {"schema_version": "2"},
                "report_signal": {"entry_fraction": fraction},
            }
        )
    assert [(e["loc"], e["type"]) for e in err.value.errors()] == [
        (("report_signal", "entry_fraction"), "literal_error")
    ]


def test_explicit_factor_policy_survives_canonical_round_trip() -> None:
    original = factor_conditions_template_document()
    raw = json.loads(canonical_strategy_json(original))
    assert raw["report_signal"]["factor_entry"]["mode"] == "factor_all"
    assert parse_strategy_document(raw) == original
    assert strategy_content_hash(raw) == strategy_content_hash(original)
