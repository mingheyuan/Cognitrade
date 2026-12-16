"""Calendar, typed evidence and provider value boundary checks."""

from __future__ import annotations

from datetime import date, datetime, timedelta, timezone
from decimal import Decimal

import pytest

from research_system.adapters.vendors.controller_pledge import parse_pledge_day
from research_system.adapters.vendors.fallback_merge import merge_provider_facts
from research_system.common.timeutil import parse_date_object, parse_iso_day_prefix
from research_system.market_data.contracts import canonical_json
from research_system.market_data.research_prompt_views import same_value_references
from research_system.runtime.providers.structured_output import strict_schema


def test_keep_local_day_before_midnight_utc() -> None:
    value = datetime(2024, 3, 1, 0, 5, tzinfo=timezone(timedelta(hours=8)))
    assert parse_date_object(value) == date(2024, 3, 1)
    assert parse_pledge_day(value) == date(2024, 3, 1)
    assert canonical_json(value) == '"2024-02-29T16:05:00Z"'


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("2024-02-29T15:40:00Z", date(2024, 2, 29)),
        ("2024-02-29 archived", date(2024, 2, 29)),
        ("20240229", date(2024, 2, 29)),
        ("2023-02-29", None),
        ("2024", None),
        ("", None),
    ],
)
def test_iso_timestamp_and_day_prefix(text: str, expected: date | None) -> None:
    assert parse_iso_day_prefix(text) == expected


def test_pledge_dates_require_full_calendar_days() -> None:
    assert parse_pledge_day("2024-02-29 note") is None
    assert parse_pledge_day("2024-02") is None
    assert parse_pledge_day("20230229") is None
    assert parse_pledge_day("20240229") == date(2024, 2, 29)


def test_distinguish_missing_facts_from_zero_and_false() -> None:
    facts = merge_provider_facts(
        primary_facts={"amount": 0, "confirmed": False, "proof": {}, "items": []},
        fallback_fact_sets=[("backup", {"amount": 1, "confirmed": True, "proof": {"ok": True}, "items": [0]})],
    )
    assert facts["amount"] == 0
    assert facts["confirmed"] is False
    assert facts["proof"] == {"ok": True}
    assert facts["items"] == [0]
    assert facts["_field_sources"] == {
        "amount": "primary", "confirmed": "primary", "proof": "backup", "items": "backup",
    }


def test_duplicate_references_keep_escaped_source_path() -> None:
    row = {"text": "x" * 600}
    encoded = same_value_references({"a/~b": row, "copy": [row]})
    assert encoded["a/~b"] == row
    assert encoded["copy"] == [{"__uzi_same_value_reference__": "/a~1~0b"}]
    assert canonical_json((Decimal("1.00"), False, None)) == '["1.00",false,null]'


def test_open_schema_is_never_closed_or_mutated() -> None:
    open_properties: dict[str, object] = {"type": "object", "additionalProperties": True}
    schema: dict[str, object] = {"anyOf": [{"type": "integer"}, open_properties]}
    assert strict_schema(schema) is None
    assert open_properties == {"type": "object", "additionalProperties": True}
    closed: dict[str, object] = {"type": "object", "properties": {"price": {"type": "number"}}}
    assert strict_schema(closed) == {**closed, "additionalProperties": False, "required": ["price"]}
    assert "required" not in closed
