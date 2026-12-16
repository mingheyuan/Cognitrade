from collections.abc import Mapping, Sequence
from datetime import date

import pytest

from research_system.strategies.backtesting.inputs import BacktestInputs
from research_system.strategies.backtesting.instruments import TradableInstrument
from research_system.strategies.backtesting.market_data_gateway import MarketDataGateway
from research_system.strategies.backtesting.technical_modes import TechnicalBacktest
from research_system.strategies.contracts import BacktestMode, StrategyDocumentV1
from research_system.strategies.errors import StrategyConflict
from research_system.strategies.models import (
    DailyReportNode,
    DailyReportSet,
    Strategy,
    StrategyAssignment,
    StrategyVersion,
)

DAY = date(2026, 8, 3)
END = date(2026, 8, 4)


class QuietSignals:
    engine_version = "fixture"

    def __init__(self, steps: list[str]) -> None:
        self.steps = steps

    def events(
        self,
        *,
        instrument: TradableInstrument,
        bars: Sequence[Mapping[str, object]],
        signals: Sequence[Mapping[str, object]],
        fast_period: int,
        slow_period: int,
    ) -> list[dict[str, object]]:
        self.steps.append(f"events-{instrument.code}")
        return []


def make_technical(
    mode: BacktestMode, steps: list[str], nodes: list[DailyReportNode]
) -> TechnicalBacktest:
    def prices(
        instrument: TradableInstrument, start: date, end: date, as_of: date
    ) -> list[dict[str, object]]:
        if instrument.code == "000905":
            assert start == DAY
        else:
            assert start == date(2026, 6, 4)
        assert end == as_of == END
        steps.append(f"prices-{instrument.code}")
        return [
            {"date": DAY.isoformat(), "open": 10, "close": 10},
            {"date": END.isoformat(), "open": 10, "close": 11},
        ]

    inputs = BacktestInputs(
        request={"initial_cash": 10000.0},
        start_date=DAY,
        end_date=END,
        mode=mode,
        strategy=Strategy(),
        version=StrategyVersion(),
        assignment=StrategyAssignment(fund_code="510300", fund_name="示例ETF"),
        document=StrategyDocumentV1(),
        signals=[],
        reports=[DailyReportSet(id="r", revision=1, as_of_date=DAY, effective_date=DAY)],
        nodes_by_report={"r": nodes},
    )
    return TechnicalBacktest(
        inputs=inputs,
        market_data_gateway=MarketDataGateway(series_loader=prices),
        signal_core=QuietSignals(steps),
        fund_signals=[
            {
                "kind": "fund",
                "id": "fund",
                "as_of_date": DAY.isoformat(),
                "effective_from": DAY.isoformat(),
                "state": "ALLOW_BUY",
            }
        ],
        benchmark_config={"category_index": True, "hs300": False},
        market_hashes={},
        control=lambda: steps.append("check"),
    )


def test_fund_collects_category_after_signal_and_control() -> None:
    steps: list[str] = []
    runner = make_technical(
        BacktestMode.FUND_ONLY,
        steps,
        [
            DailyReportNode(
                node_type="fund_report", source_json={"fund_type": "ETF", "benchmark_name": "中证500"}
            )
        ],
    )
    result = runner.run_fund_only()
    assert steps == ["prices-510300", "check", "events-510300", "check", "prices-000905"]
    assert result.benchmarks["category_index"]["return_pct"] == 10
    assert list(runner.market_hashes) == ["SH:510300", "INDEX:SH:000905"]


def test_holdings_check_signal_before_loading_each_symbol() -> None:
    steps: list[str] = []
    runner = make_technical(
        BacktestMode.HOLDINGS_PORTFOLIO,
        steps,
        [
            DailyReportNode(
                node_type="holding_uzi", status="completed", subject_code=code, disclosed_weight_pct=10
            )
            for code in ["600000", "000001"]
        ],
    )
    with pytest.raises(StrategyConflict) as failure:
        runner.run_holdings([{"subject_code": "000001", "kind": "holding_stock"}])
    assert failure.value.code == "holding_signal_missing"
    assert steps == ["check", "prices-000001", "events-000001", "check", "check"]
    assert list(runner.market_hashes) == ["SZ:000001"]
