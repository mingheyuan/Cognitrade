from collections.abc import Iterator
from dataclasses import dataclass
from unittest.mock import patch

import pytest

from research_system.runtime import event_store


@dataclass(frozen=True)
class Row:
    path: str = "rows"
    item_required_keys: tuple[str, ...] = ("price",)


@dataclass
class Observation:
    attributes: dict[str, object]
    body: dict[str, object]


@pytest.fixture
def fields() -> Iterator[list[Observation]]:
    rows: list[Observation] = []

    def emit(
        name: str,
        *,
        attributes: dict[str, object],
        body: dict[str, object] | None = None,
    ) -> None:
        if name == "data.field":
            assert body is not None
            rows.append(Observation(attributes, body))

    with (
        patch.object(event_store, "telemetry_enabled", return_value=True),
        patch.object(event_store, "telemetry_event", side_effect=emit),
    ):
        yield rows


def test_indexed_and_shared_sources_remain_separate(fields: list[Observation]) -> None:
    event_store.observe_data_fields(
        payload={"rows": [{"price": 0}, {"price": False}, {}, {"price": None}]},
        field_sources={
            "rows.0.price": "first",
            "rows.*.price": "shared",
            "$": "default",
        },
        attributes={"dimension": "custom"},
        row_requirements=(Row(),),
    )
    by_source = {
        entry.attributes["provider"]: entry.attributes
        for entry in fields
        if entry.attributes["field_path"] == "rows.*.price"
    }
    assert set(by_source) == {"first", "shared"}
    assert by_source["first"]["field_state"] == "present"
    shared = by_source["shared"]
    assert shared["field_state"] == "mixed"
    assert shared["field_status"] == "required_gap"
    assert shared["missing_count"] == shared["empty_count"] == 2
    assert shared["value_count"] == 3


def test_field_waiver_does_not_excuse_absent_rows(fields: list[Observation]) -> None:
    event_store.observe_data_fields(
        payload={"rows": [{"price": ""}, {"other": "hidden"}]},
        field_sources={
            "rows": {
                "provider": "A",
                "origin": "derived",
                "source_url": "https://u:p@example.test/data?key=secret#r",
            }
        },
        attributes={"dimension": "custom"},
        row_requirements=(Row(),),
        allowed_empty_fields={"rows.*.price": "no quote"},
    )
    [price] = [
        entry for entry in fields if entry.attributes["field_path"] == "rows.*.price"
    ]
    assert (
        price.attributes["allowed_empty_count"]
        == price.attributes["missing_count"]
        == 1
    )
    assert price.attributes["field_status"] == "required_gap"
    assert price.attributes["empty_reason"] == "no quote"
    assert price.attributes["origin_type"] == "derived"
    assert price.attributes["source_binding"] == "rows"
    assert price.body == {
        "source": {
            "provider": "A",
            "origin": "derived",
            "source_url": "https://example.test/data",
        }
    }
    assert "hidden" not in repr(fields)


def test_gap_disclosure_is_not_a_native_data_requirement(
    fields: list[Observation],
) -> None:
    payload: dict[str, object] = {
        "availability": "historically_unavailable",
        "excluded_from_scoring": True,
        "message": "",
        "reason_code": None,
        "quality_status": None,
        "data_gap": None,
        "price_evidence": {"errors": []},
    }
    event_store.observe_data_fields(
        payload=payload,
        field_sources={},
        attributes={"dimension": "custom"},
        required_fields=tuple(payload),
    )
    by_path = {f.attributes["field_path"]: f.attributes for f in fields}
    assert by_path["message"]["field_status"] == "metadata"
    assert by_path["data_gap"]["field_status"] == "diagnostic"
    assert by_path["price_evidence.errors"]["field_status"] == "diagnostic"
    assert all(not row["data_missing"] for row in by_path.values())


def test_contract_registry_failure_keeps_row_requirements(
    fields: list[Observation],
) -> None:
    with (
        patch.object(
            event_store, "_native_field_contracts", side_effect=OSError("unavailable")
        ),
        patch.object(event_store, "record_runtime_failure") as log,
    ):
        event_store.observe_data_fields(
            payload={"rows": [{"other": 1}]},
            field_sources={},
            attributes={"dimension": "custom"},
            row_requirements=[Row()],
        )
    [missing] = [
        entry.attributes for entry in fields if entry.attributes["data_missing"]
    ]
    assert missing["contract_basis"] == "ingestion"
    assert missing["field_path"] == "rows.*.price"
    assert missing["native_contract_version"] == "unavailable"
    log.assert_called_once()
    assert log.call_args.args[0] == "telemetry.field_contract"
