from __future__ import annotations

from datetime import date
from pathlib import Path
from unittest.mock import Mock

import pytest

from research_system.common.hashing import content_hash
from research_system.contracts.report_sources import HoldingReportSource
from research_system.strategies.database import StrategyDatabase
from research_system.strategies.factors import extract_uzi_score, parse_factor_source
from research_system.strategies.models import DailyReportNode, DailyReportSet
from research_system.strategies.orchestration import ReportOrchestrationService
from research_system.strategies.reports.canonical import (
    adopt_completed_node,
    read_uzi_source,
)
from research_system.strategies.service import OwnerScope

SCOPE = OwnerScope("tenant", "user", "actor")
DAY = date(2026, 8, 3)


@pytest.mark.parametrize("versioned", [False, True])
def test_report_and_canonical_views_retain_unversioned_provenance(tmp_path: Path, versioned: bool) -> None:
    raw = {
        "canonical_artifact_id": "native", "canonical_content_hash": "a" * 64, "critical_count": 0,
        "context_link_artifact_id": "context", "synthesis": {"overall_score": 0.0},
    }
    stored = HoldingReportSource.from_db(raw).to_db() if versioned else raw
    db = StrategyDatabase("sqlite:///:memory:")
    db.create_schema()
    service = ReportOrchestrationService(
        db, workspace_root=tmp_path, run_service=Mock(), holding_report_service=Mock(), start_scheduler=False,
    )
    try:
        with db.session() as session:
            report = DailyReportSet(
                tenant_id="tenant", user_id="user", fund_code="020464", as_of_date=DAY,
                effective_date=date(2026, 8, 4), pin_set_hash="pin", max_top_n=1,
            )
            session.add(report)
            session.flush()
            report_id = report.id
            node = DailyReportNode(
                tenant_id="tenant", user_id="user", report_set_id=report_id, node_type="holding_uzi",
                subject_code="688012", status="completed", canonical_key="key", source_json=stored,
                run_id="report-run", artifact_id="context", content_hash="a" * 64,
            )
            session.add(node)
            session.flush()
            adopted = adopt_completed_node(SCOPE, "key", "688012", DAY, "pin", node)
            assert adopted.source_json == raw
            assert content_hash(adopted.source_json) == content_hash(raw)
            verify = Mock(return_value={"status": "verified"})
            reused = read_uzi_source(
                Mock(side_effect=AssertionError("unexpected artifact load")), verify, SCOPE,
                {"symbol": "688012", "canonical_reused": True}, previous=node, report_manifest=None,
            )
            assert reused[1:3] == ("native", "a" * 64)
            assert reused[0] == {**raw, "reference_price_evidence": {"status": "verified"}}
            assert node.source_json == stored
        view = service.get_report_set(SCOPE, report_id)
        assert view["nodes"][0]["source"] == raw
    finally:
        service.close()
        db.close()


def test_signal_factor_read_reuses_the_validated_model_including_zero() -> None:
    source = HoldingReportSource.from_db({"results": [{"synthesis": {"overall_score": 0.0}}]})
    assert parse_factor_source({"source": source}) is source
    assert extract_uzi_score({"source": source}) == 0.0
