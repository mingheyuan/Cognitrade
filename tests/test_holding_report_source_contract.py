from __future__ import annotations

from datetime import date

import pytest
from pydantic import ValidationError

from domain_packs.finance_ashare.subagents.uzi_recovery import (
    content_hash,
    native_recovery,
)
from research_system.contracts.report_sources import HoldingReportSource
from research_system.market_data.report_repairs import report_repair_plan
from research_system.strategies.factors import (
    extract_uzi_score,
    extract_uzi_stock_factors,
)


def test_missing_lineage_and_explicit_null_are_distinct() -> None:
    direct = HoldingReportSource.from_db({"report_allowed": True})
    missing = HoldingReportSource.from_db({"report_allowed": True, "canonical_artifact_id": None})
    assert not direct.has_canonical_reference
    assert missing.has_canonical_reference
    assert missing.canonical_artifact_id is None
    assert "canonical_artifact_id" not in direct.public_payload()
    assert missing.public_payload()["canonical_artifact_id"] is None


def test_versioned_round_trip_preserves_raw_evidence_and_recovery_hash() -> None:
    raw = {"dimensions": {"2_kline": {"data": {"updated_at": "source-time", "values": [0, None, False]}}}}
    record = {"source_commit": "native", "profile": "deep", "results": [{"raw": raw}], "opaque": [3, 2, 1]}
    source = HoldingReportSource.from_db(record)
    assert HoldingReportSource.from_db(source.to_db()).public_payload() == record
    assert "schema_version" not in record
    expected = content_hash({"source_commit": "native", "profile": "deep", "raw": [raw]})
    assert native_recovery(source)["input_hash"] == expected


def test_current_history_takes_precedence_over_old_exhaustion() -> None:
    previous = {"exhausted_reason": "unchanged_recovery_state_after_recompute"}
    stale = HoldingReportSource.from_db({"results": [{}], "recovery_history": [previous]})
    fresh = HoldingReportSource.from_db({"results": [{"recovery_history": []}], "recovery_history": [previous]})
    assert native_recovery(stale)["kind"] == "no_progress"
    assert native_recovery(fresh)["kind"] == "unknown"


def test_empty_stored_source_still_records_an_interrupted_worker() -> None:
    source = HoldingReportSource.from_db({})
    assert native_recovery(source, run_status="paused") == native_recovery({}, run_status="paused")
    assert native_recovery(source, run_status="paused")["retryable"]


def test_factor_reader_preserves_zero_and_native_order() -> None:
    data = {"results": [{"synthesis": {"overall_score": 0}}, {"synthesis": {"overall_score": 75}}]}
    stored = HoldingReportSource.from_db(data).to_db()
    assert extract_uzi_score({"source_json": stored}) == 0
    assert extract_uzi_stock_factors({"source_json": stored}) == extract_uzi_stock_factors({"source": data})


def test_repair_uses_original_observation_and_rejects_unverified_lead(caplog: pytest.LogCaptureFixture) -> None:
    raw = {"dimensions": {"3_macro": {
        "_market_data_observation": {"reason_code": "native_empty_input_not_retained"},
    }}}
    stage = {
        "input_gaps": ["3_macro:frozen_citations_unavailable"],
        "pending_evidence": [{"dimension": "3_macro", "url": "https://www.pbc.gov.cn/a?access_token=secret"}],
    }
    source = HoldingReportSource.from_db({"results": [{"raw": raw, "qualitative_execution": stage}]})
    day = date(2026, 8, 19)
    plan = report_repair_plan(source.to_db(), symbol="600519", as_of=day, today=day)
    assert plan["dimensions"][0]["reason"] == "native_empty_input_not_retained"
    assert plan["pending_evidence"] == []
    assert "reports.invalid_evidence_lead" in caplog.text
    assert "secret" not in caplog.text


def test_nested_validation_failure_has_path_without_raw_text() -> None:
    with pytest.raises(ValidationError) as caught:
        HoldingReportSource.from_db({"results": [{"self_review": {"issues": "private text"}}]})
    assert caught.value.errors()[0]["loc"] == ("results", 0, "self_review", "issues")
    assert "private text" not in str(caught.value)


def test_unknown_version_never_uses_the_direct_artifact_path() -> None:
    with pytest.raises(ValidationError, match="schema_version"):
        HoldingReportSource.from_db({"schema_version": "2"})
