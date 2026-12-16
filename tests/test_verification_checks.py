from __future__ import annotations

from collections.abc import Mapping
from datetime import date, timedelta
from pathlib import Path
from unittest.mock import Mock

import pytest
from sqlalchemy.orm import Session

from research_system.strategies.backtesting.result_store import (
    ContentAddressedResultStore,
)
from research_system.strategies.contracts import system_template_document
from research_system.strategies.models import (
    BacktestRun,
    BacktestSignalLink,
    DailyReportSet,
    StrategyVersion,
    TradeSignal,
)
from research_system.strategies.verification import (
    DEFAULT_VERIFICATION_THRESHOLDS,
    StrategyVerificationService,
)

DAY = date(2026, 3, 3)


class _Case:
    def __init__(self, root: Path) -> None:
        self.store = ContentAddressedResultStore(root)
        self.trade: dict[str, object] = {
            "signal_id": "s",
            "strategy_version_id": "v",
            "strategy_content_hash": "hash",
            "signal_lineage": [
                None,
                {"signal_id": "s", "source_report_set_id": "report"},
            ],
            "source_report_set_ids": ["report"],
            "fees": {
                "commission": 10,
                "transfer_fee": 0,
                "stamp_duty": 0,
                "subscription_fee": 0,
                "redemption_fee": 0,
                "total": 10,
            },
        }
        self.signal = TradeSignal(
            strategy_version_id="v",
            effective_from=DAY,
            source_report_set_id="report",
            coverage=0.6,
        )
        self.report = DailyReportSet(
            as_of_date=DAY - timedelta(days=1), status="final_partial", source_hash="rh"
        )
        self.version = StrategyVersion(
            id="v", document_json=system_template_document().model_dump(mode="json")
        )
        self.run = BacktestRun(
            id="original",
            status="completed",
            strategy_version_id="v",
            strategy_content_hash="hash",
            initial_cash=1000,
            metrics_json={},
        )
        self.replay: BacktestRun | None = BacktestRun(id="matching")
        self.result: dict[str, object] = {
            "trades": [None, self.trade],
            "equity_curve": [None] + [{"equity": 1000}] * 20,
            "benchmarks": {
                "fund_buy_and_hold": {"return_pct": 0},
                "hs300": {"return_pct": 7},
            },
            "metrics": {
                "max_drawdown_pct": -40,
                "annualized_return_pct": 4,
                "total_return_pct": 10,
                "turnover_pct": 50,
                "total_fees": 10,
                "sharpe": 1,
            },
        }

    def check(self) -> Mapping[str, Mapping[str, object]]:
        session = Mock(spec=Session)
        session.scalars.return_value = [
            BacktestSignalLink(signal_id="s", trading_date=DAY)
        ]
        session.get.side_effect = [self.signal, self.report]
        session.scalar.return_value = self.replay
        self.run.result_object_uri = self.store.put_json(self.result).uri
        return StrategyVerificationService(Mock())._checks(
            session, self.run, DEFAULT_VERIFICATION_THRESHOLDS, version=self.version
        )


@pytest.fixture
def case(tmp_path: Path) -> _Case:
    return _Case(tmp_path)


def test_single_signal_and_zero_return_benchmark_keep_their_priority(
    case: _Case,
) -> None:
    checks = case.check()
    assert len(checks) == 15
    assert all(row["passed"] for row in checks.values())
    assert checks["sample_days"]["actual"] == 20
    assert checks["excess_return"]["actual"] == 10.0
    assert checks["fee_impact"]["actual"] == 1.0
    assert checks["coverage"]["actual"] == {"minimum_observed": 0.6, "required": 0.6}


def test_list_of_signal_ids_takes_precedence_over_single_field(case: _Case) -> None:
    case.trade["signal_ids"] = ["s", "unlinked"]
    checks = case.check()
    assert checks["lineage_complete"] == {
        "passed": False,
        "required": True,
        "actual": {
            "trade_signal_count": 2,
            "link_count": 1,
            "trade_fields_complete": False,
        },
    }
    assert checks["report_lineage_complete"]["passed"]


def test_wrong_report_id_in_trade_only_breaks_trade_lineage(case: _Case) -> None:
    case.trade["source_report_set_ids"] = ["different-report"]
    checks = case.check()
    assert not checks["lineage_complete"]["passed"]
    assert checks["report_lineage_complete"]["passed"]


def test_same_day_report_and_non_final_status_fail_separate_checks(case: _Case) -> None:
    case.report.as_of_date = DAY
    case.report.status = "draft"
    checks = case.check()
    assert not checks["no_lookahead"]["passed"]
    assert not checks["report_lineage_complete"]["passed"]
    assert checks["lineage_complete"]["passed"]


def test_fee_keys_and_signal_coverage_are_independent_of_trade_count(
    case: _Case,
) -> None:
    case.trade["fees"] = {"total": 10}
    case.signal.coverage = 0.59
    checks = case.check()
    assert not checks["fees_complete"]["passed"]
    assert not checks["coverage"]["passed"]
    assert checks["signal_count"]["passed"]


def test_stored_metrics_override_file_metrics_and_replay_is_required(
    case: _Case,
) -> None:
    case.run.metrics_json = {
        "max_drawdown_pct": -40.01,
        "total_return_pct": 3,
        "total_fees": 110,
    }
    case.replay = None
    checks = case.check()
    assert not checks["maximum_drawdown"]["passed"]
    assert checks["excess_return"]["actual"] == 3
    assert not checks["fee_impact"]["passed"]
    assert checks["deterministic_replay"] == {
        "passed": False,
        "required": True,
        "actual": {"matching_backtest_id": None},
    }
