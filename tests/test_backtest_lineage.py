from datetime import date

import pytest

from research_system.strategies.backtesting import lineage, service
from research_system.strategies.errors import StrategyDomainError
from research_system.strategies.models import (
    Strategy,
    StrategyAssignment,
    StrategyVersion,
    TradeSignal,
)


def test_signal_selection_exports_remain_available() -> None:
    assert service.prune_dominated_signals is lineage.prune_dominated_signals
    assert service.native_plan_readiness is lineage.native_plan_readiness


def trace(trades: list[dict[str, object]]) -> list[lineage.LineageLink]:
    signals = [
        TradeSignal(
            id=key, kind=kind, subject_code=code, source_report_set_id=report, strategy_version_id="v"
        )
        for key, kind, code, report in [
            ("f", "fund", "020464", "fund-report"),
            ("h", "holding_stock", "600001", "stock-report"),
        ]
    ]
    traced = lineage.enrich_trade_lineage(
        trades,
        signals=signals,
        report_ids={"execution", "fund-report", "stock-report"},
        strategy=Strategy(id="s"),
        version=StrategyVersion(id="v", content_hash="hash"),
        assignment=StrategyAssignment(id="a"),
    )
    return lineage.lineage_links(traced)


def test_reports_keep_execution_first_and_links_use_last_same_day_reason() -> None:
    trades: list[dict[str, object]] = [
        {"signal_ids": ["h", "f", "h"], "date": "2026-11-10", "source_report_set_id": "execution"},
        {"signal_id": "h", "date": "2026-11-10", "technical_reason": "重新平衡"},
        {"signal_ids": ["f"], "date": "2026-11-11", "technical_reason": "长" * 129},
    ]
    links = trace(trades)
    assert trades[0]["signal_ids"] == ["h", "f"]
    assert trades[0]["source_report_set_ids"] == ["execution", "stock-report", "fund-report"]
    assert links == [
        {"signal_id": "h", "trading_date": date(2026, 11, 10), "usage_reason": "重新平衡"},
        {"signal_id": "f", "trading_date": date(2026, 11, 10), "usage_reason": "strategy_execution"},
        {"signal_id": "f", "trading_date": date(2026, 11, 11), "usage_reason": "长" * 128},
    ]


@pytest.mark.parametrize(
    ("fields", "code", "details"),
    [
        ({"signal_ids": []}, "backtest_trade_lineage_missing", {}),
        (
            {"signal_ids": ["h", "x", "y", "x"]},
            "backtest_trade_signal_unknown",
            {"signal_ids": ["x", "y"]},
        ),
        (
            {"signal_id": "h", "source_report_set_id": "x"},
            "backtest_trade_report_unknown",
            {"report_set_id": "x"},
        ),
    ],
)
def test_invalid_lineage_fails_before_links(
    fields: dict[str, object], code: str, details: dict[str, object]
) -> None:
    with pytest.raises(StrategyDomainError) as exc:
        trace([{"date": "2026-11-10", **fields}])
    assert exc.value.code == code
    assert exc.value.status_code == 500
    assert exc.value.details == details
