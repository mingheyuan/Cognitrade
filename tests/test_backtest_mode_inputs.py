from datetime import date, timedelta

from research_system.strategies.backtesting.inputs import (
    BacktestInputs,
    build_report_schedule,
    holding_name,
)
from research_system.strategies.contracts import (
    BacktestMode,
    StrategyDocument,
    StrategyDocumentV1,
    StrategyDocumentV2,
)
from research_system.strategies.models import (
    DailyReportNode,
    DailyReportSet,
    Strategy,
    StrategyAssignment,
    StrategyVersion,
)

START = date(2026, 11, 9)


def mode_inputs(document: StrategyDocument) -> BacktestInputs:
    return BacktestInputs(
        request={"initial_cash": "1000.25"},
        start_date=START,
        end_date=date(2026, 11, 12),
        mode=BacktestMode.HOLDINGS_PORTFOLIO,
        strategy=Strategy(),
        assignment=StrategyAssignment(),
        version=StrategyVersion(),
        document=document,
        reports=[],
        nodes_by_report={},
        signals=[],
    )


def test_only_technical_mode_uses_slow_period_warmup() -> None:
    document = StrategyDocumentV1()
    document.execution.slow_period = 31
    assert mode_inputs(document).warmup_start == START - timedelta(days=93)
    report = mode_inputs(StrategyDocumentV2())
    assert report.warmup_start == START
    assert report.initial_cash == 1000.25


def test_report_replay_uses_disclosed_weights_including_unavailable_holdings() -> None:
    reports = [
        DailyReportSet(id="r", as_of_date=START, effective_date=START + timedelta(days=1), revision=2)
    ]
    nodes = {
        "r": [
            DailyReportNode(
                node_type="holding_uzi",
                subject_code="600001",
                status="completed",
                disclosed_weight_pct=10,
                effective_weight_pct=4,
            ),
            DailyReportNode(
                node_type="holding_uzi", subject_code="600002", status="failed", disclosed_weight_pct=8
            ),
            DailyReportNode(node_type="fund_report", subject_code="020464", status="completed"),
        ]
    }
    assert build_report_schedule(reports, nodes)[0]["target_weights"] == {"600001": 0.04}
    assert build_report_schedule(reports, nodes, include_unavailable=True)[0]["target_weights"] == {
        "600001": 0.10,
        "600002": 0.08,
    }


def test_holding_name_follows_latest_named_report() -> None:
    nodes = {
        key: [DailyReportNode(subject_code="600001", subject_name=name)]
        for key, name in [("old", "原名"), ("next", "新名"), ("latest", None)]
    }
    assert holding_name("600001", nodes) == "新名"
    assert holding_name("600002", nodes) == "600002"
