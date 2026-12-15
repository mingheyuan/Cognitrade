from __future__ import annotations

from datetime import date
from unittest.mock import Mock

import pytest

from domain_packs.finance_ashare.skills.text_snapshot import (
    NativeTextSnapshot,
    TextDimension,
)
from research_system.schemas.snapshots import VerifiedSnapshot


@pytest.mark.parametrize(
    ("kind", "reasons"),
    [
        ("events", ["current_only", "unbounded_search"]),
        ("sentiment", ["unbounded_news", "unbounded_search"]),
        ("policy", ["unbounded_news"]),
    ],
)
def test_unbounded_sources_are_not_run_on_historical_days(
    kind: TextDimension, reasons: list[str]
) -> None:
    result = NativeTextSnapshot(kind, "skill", "test", "600000", date(2026, 11, 12))
    read = Mock()
    result.add_news(read)
    result.add_search("field", read)
    read.assert_not_called()
    assert [row["reason_code"] for row in result.trace] == reasons
    assert all(row["status"] == "not_queried" for row in result.trace)
    assert all(("error_type" in row) == (kind != "events") for row in result.trace)


@pytest.mark.parametrize("kind", ["events", "sentiment", "policy"])
def test_search_failure_keeps_independent_facts_and_redacts_details(
    kind: TextDimension, caplog: pytest.LogCaptureFixture
) -> None:
    result = NativeTextSnapshot(kind, "skill", "test", "600000", None)
    result.facts["observation"] = 1
    result.add_search("field", Mock(side_effect=TimeoutError("confidential URL")))
    assert result.facts == {"observation": 1}
    assert result.trace[0]["error_type"] == "TimeoutError"
    assert result.trace[0]["provider_id"] == f"ddgs_{kind}"
    assert ("reason_code" in result.trace[0]) == (kind == "sentiment")
    assert f"{kind}.search failed type=TimeoutError" in caplog.text
    assert "confidential URL" not in caplog.text


def test_first_available_source_owns_the_snapshot() -> None:
    result = NativeTextSnapshot("events", "skill", "name", "600000", None)
    result.add_news(
        lambda: {
            "sources": {"wire": [1]},
            "source_trace": [{"source_id": "wire", "status": "available"}],
        }
    )
    result.add_search("web_events", lambda: {"results": [1], "result_count": 1})
    row = VerifiedSnapshot.model_validate(
        result.finish(available=True, high_confidence=False, theme=None)
    )
    assert row.source.source_id == "wire"
    assert row.source_trace[-1] == {
        "provider_id": "ddgs_events",
        "source_id": "ddgs",
        "status": "available",
        "count": 1,
    }
    assert row.facts["availability"] == "available"
    assert row.source_confidence == "medium"
