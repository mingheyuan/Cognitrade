from __future__ import annotations

from domain_packs.finance_ashare.native_sources import (
    SOURCE_DEADLINE,
    bounded_enrichment,
    merge_native_missing,
)
from domain_packs.finance_ashare.vendor.uzi_3_9_2 import source_priority


def test_deadline_context_reaches_enrichment_and_restores_caller() -> None:
    initial = SOURCE_DEADLINE.get()
    with source_priority.source_deadline_scope(71.5):
        assert SOURCE_DEADLINE.get() == 71.5
        result = bounded_enrichment(
            lambda: {"value": SOURCE_DEADLINE.get()}, timeout=5.0
        )
        assert result == {"value": 71.5}
    assert SOURCE_DEADLINE.get() == initial


def test_expired_source_budget_does_not_invoke_source() -> None:
    def forbidden() -> dict[str, object]:
        raise AssertionError("expired source")

    assert bounded_enrichment(forbidden, timeout=0.0) == {"_timeout": True}


def test_existing_facts_survive_timed_out_native_source() -> None:
    result = merge_native_missing({"data": {"metric": 5}}, {"_timeout": True})
    assert result["data"] == {"metric": 5}
    assert result["_native_fallback_status"] == "timeout"
