from __future__ import annotations

from datetime import UTC, date, datetime
from pathlib import Path
from unittest.mock import Mock

import pytest

from research_system.common.hashing import content_hash
from research_system.strategies.database import StrategyDatabase
from research_system.strategies.models import DailyReportNode, DailyReportSet
from research_system.strategies.reports.report_sets import (
    ReportSetStore,
    parse_availability,
    settle_report,
)
from research_system.strategies.repository import StrategyRepository
from research_system.strategies.service import OwnerScope

DAY = date(2026, 8, 3)
OWNER = OwnerScope("tenant", "user", "actor")


def building_report() -> DailyReportSet:
    return DailyReportSet(
        id="daily",
        tenant_id="tenant",
        user_id="user",
        fund_code="020464",
        as_of_date=DAY,
        effective_date=date(2026, 8, 4),
        pin_set_hash="pin",
        source_artifact_id="fund-artifact",
        max_top_n=2,
        revision=3,
        status="building",
        data_gaps_json=["late"],
    )


@pytest.mark.parametrize(
    "weights,expected",
    [((20.0, 80.0), 0.2), ((80.0, 20.0), 0.8), ((0.0, 0.0), None), ((None, 5.0), None), ((2.0, -1.0), None)],
)
def test_finalization_preserves_weight_availability_and_node_order(
    weights: tuple[float | None, float],
    expected: float | None,
) -> None:
    report = building_report()
    nodes = [
        DailyReportNode(id="fund", node_type="fund_report", status="completed", content_hash="f"),
        DailyReportNode(id="z", node_type="holding_uzi", status="completed", effective_weight_pct=weights[0]),
        DailyReportNode(id="a", node_type="holding_uzi", status="failed", effective_weight_pct=weights[1]),
    ]
    settle_report(report, nodes, batch_id="batch", batch_gaps=["late", "gap"], failed_symbols=["688012"])
    assert report.weight_coverage == expected
    assert report.count_coverage == 0.5
    assert report.coverage == (0.5 if expected is None else min(0.5, expected))
    assert report.data_gaps_json == ["late", "gap", "holding_uzi_incomplete"]
    assert report.status == "final_partial"
    assert report.source_hash == content_hash(
        {
            "fund_artifact": "fund-artifact",
            "revision": 3,
            "batch_id": "batch",
            "nodes": [
                {"id": "fund", "content_hash": "f", "status": "completed"},
                {"id": "z", "content_hash": None, "status": "completed"},
                {"id": "a", "content_hash": None, "status": "failed"},
            ],
        }
    )


def test_second_finalization_reads_supported_failures_without_writing_links(tmp_path: Path) -> None:
    database = StrategyDatabase("sqlite:///:memory:")
    database.create_schema()
    reader = Mock(return_value=({"report_allowed": False}, None, None, 0.0, ["failed"]))
    store = ReportSetStore(database, StrategyRepository(), tmp_path, reader)
    batch = {
        "holdings": [
            {"symbol": "688012", "supported": True, "status": "failed", "fund_weight_pct": 15},
            {"symbol": "000001", "supported": False, "status": "unsupported", "fund_weight_pct": 5},
        ]
    }
    try:
        with database.session() as session:
            session.add(building_report())
        failed = store.finalize_report_set(
            OWNER, report_set_id="daily", batch=batch, frozen={}, pin_hash="x", as_of=DAY
        )
        assert failed == ["688012"]
        board = tmp_path / "strategy_reports" / "daily" / "artifact_board.jsonl"
        original = board.read_bytes()
        assert len(original.splitlines()) == 2
        repeated = store.finalize_report_set(
            OWNER, report_set_id="daily", batch=batch, frozen={}, pin_hash="x", as_of=DAY
        )
        assert repeated == failed
        assert reader.call_count == 2
        assert board.read_bytes() == original
    finally:
        database.close()


def test_fund_availability_keeps_offsets_and_uses_first_observation_when_retrieval_is_absent() -> None:
    first, retrieved, published = parse_availability(
        {
            "availability": {"first_seen_at": "2026-08-03T08:15:00+08:00", "published_at": "2026-07-31T23:00:00Z"},
        }
    )
    assert first == retrieved == datetime(2026, 8, 3, 0, 15, tzinfo=UTC)
    assert published == datetime(2026, 7, 31, 23, tzinfo=UTC)
