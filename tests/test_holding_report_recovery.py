"""Persisted artifacts and recovery fingerprints in the fund report service."""

from copy import deepcopy

import pytest

from research_system.api.fund_holding_report_service import FundHoldingReportService


def native(
    identifier: str, status: str, issues: list[dict[str, object]]
) -> dict[str, object]:
    return {
        "artifact_id": identifier,
        "artifact_type": "uzi_native_analysis",
        "status": status,
        "risk_flags": ["stale", "prior"],
        "content": {
            "report_allowed": True,
            "critical_count": 0,
            "data_gap": ["prior", "missing"],
            "results": [{"self_review": {"issues": issues}}],
        },
    }


@pytest.mark.parametrize(
    ("reference", "available"), [("n2", True), ("n1", False), ("expired", False)]
)
def test_last_active_analysis_controls_delivery_with_all_active_gaps(
    reference: str, available: bool
) -> None:
    service = object.__new__(FundHoldingReportService)
    artifacts = [
        native("n1", "active", [{"severity": "warning", "issue": "gap1"}]),
        native("n2", "active", [{"severity": "warning", "dim": "valuation"}]),
        native("expired", "stale", [{"severity": "warning", "issue": "old"}]),
        {
            "artifact_type": "research_report",
            "content": {
                "report_allowed": True,
                "native_analysis_artifact_id": reference,
            },
        },
    ]
    assert service._report_state({"artifacts": artifacts}) == (
        available,
        ["stale", "prior", "missing", "gap1", "valuation"],
    )


def test_mixed_critical_issues_keep_both_fixes_and_remove_duplicate_diagnostics() -> (
    None
):
    timeout: dict[str, object] = {
        "dim": "agent_analysis",
        "issue": "ModelError  无结果",
        "severity": "critical",
        "evidence": "llm_transport_timeout",
    }
    gap: dict[str, object] = {
        "dim": "financial",
        "issue": "缺报表",
        "severity": "critical",
        "suggested_fix": "run.py",
    }
    duplicate: dict[str, object] = {
        "dim": "agent_analysis",
        "issue": "agent_analysis.json 不存在",
        "severity": "critical",
    }
    detail = {"artifacts": [native("n", "active", [timeout, duplicate, gap, timeout])]}
    message = FundHoldingReportService._terminal_report_error(detail, "gated")
    assert message.count("运行异常 无结果") == 1
    assert "agent_analysis.json" not in message
    assert "冻结报告不联网补采" in message
    assert message.index("运行异常") < message.index("缺报表")
    assert "输入缺口需先在数据中心补齐" in message


def test_evidence_changes_progress_but_runtime_ticks_do_not() -> None:
    detail: dict[str, list[dict[str, object]]] = {
        "artifacts": [
            {
                "artifact_type": "snapshot",
                "content": {"elapsed_seconds": 1, "raw": {"elapsed_seconds": 1}},
            }
        ]
    }
    before = FundHoldingReportService._recovery_fingerprint(detail)
    updated = deepcopy(detail)
    updated["artifacts"][0]["content"] = {
        "elapsed_seconds": 2,
        "raw": {"elapsed_seconds": 1},
    }
    assert FundHoldingReportService._recovery_fingerprint(updated) == before
    updated["artifacts"][0]["content"] = {
        "elapsed_seconds": 2,
        "raw": {"elapsed_seconds": 2},
    }
    assert FundHoldingReportService._recovery_fingerprint(updated) != before
