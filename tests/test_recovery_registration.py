"""Keep report repair and supervision on the same native recovery rules."""

from domain_packs.finance_ashare.subagents import uzi_recovery
from research_system.contracts.report_sources import NativeReportContent
from research_system.market_data import report_repairs
from research_system.runtime import finance


def test_recovery_accepts_the_typed_report_and_the_legacy_content() -> None:
    recovery = finance.report_recovery
    assert recovery is uzi_recovery
    assert report_repairs.native_recovery is uzi_recovery.native_recovery
    source = NativeReportContent(report_allowed=True)
    typed = recovery.native_recovery(source)
    assert typed["kind"] == "complete"
    assert typed == recovery.native_recovery({"report_allowed": True})


def test_recovery_progress_excludes_run_metadata_but_keeps_raw_evidence() -> None:
    recovery = finance.report_recovery
    first = {"run_id": "a", "raw": {"run_id": "1"}}
    second = {"run_id": "b", "raw": {"run_id": "1"}}
    third = {"run_id": "b", "raw": {"run_id": "2"}}
    assert recovery.content_hash(first) != recovery.content_hash(second)
    assert recovery.recovery_content_hash(first) == recovery.recovery_content_hash(second)
    assert recovery.recovery_content_hash(second) != recovery.recovery_content_hash(third)
