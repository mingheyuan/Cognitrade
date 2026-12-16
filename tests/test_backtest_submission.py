from datetime import date
from pathlib import Path
from unittest.mock import Mock, patch

import pytest

from research_system.strategies.backtesting.market_data_gateway import MarketDataGateway
from research_system.strategies.backtesting.service import StrategyBacktestService
from research_system.strategies.contracts import BacktestMode
from research_system.strategies.database import StrategyDatabase
from research_system.strategies.errors import StrategyConflict
from research_system.strategies.service import OwnerScope


@pytest.mark.parametrize(
    ("outcome", "reason"),
    [
        ({"signal_count": 0}, "backtest_signals_missing"),
        (
            {
                "market_data_missing": [{"symbol": "600001"}],
                "report_plan_blockers": [{"reason": "gap"}],
            },
            "backtest_market_data_incomplete",
        ),
        (
            {
                "report_plan_blockers": [{"reason": "gap"}],
                "executable_plan_coverage": 0,
            },
            "backtest_report_plans_blocked",
        ),
        ({}, "backtest_conditions_outside_period"),
        ({"can_run": True}, "backtest_reports_incomplete"),
    ],
)
def test_submission_rejects_before_opening_transaction(
    tmp_path: Path, outcome: dict[str, object], reason: str
) -> None:
    database = Mock(spec=StrategyDatabase)
    service = StrategyBacktestService(
        database,
        market_data_gateway=MarketDataGateway(series_loader=lambda *_: []),
        object_store_root=tmp_path,
        recover=False,
    )
    summary = {
        "signal_model": "report_conditions_v1",
        "signal_count": 1,
        "can_run": False,
        "missing_report_dates": [date(2026, 8, 4)],
        **outcome,
    }
    try:
        with (
            patch.object(service, "preflight", return_value=summary) as preflight,
            pytest.raises(StrategyConflict) as error,
        ):
            service.create(
                OwnerScope("t", "u", "actor"),
                strategy_version_id="v",
                fund_code="020464",
                mode=BacktestMode.HOLDINGS_PORTFOLIO,
                start_date=date(2026, 8, 3),
                end_date=date(2026, 8, 5),
                initial_cash=10000.0,
                report_policy="require_complete",
            )
        assert error.value.code == reason
        preflight.assert_called_once()
        database.session.assert_not_called()
    finally:
        service.close()
