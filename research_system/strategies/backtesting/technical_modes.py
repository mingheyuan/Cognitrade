"""Technical signal backtests for a fund or its disclosed holdings."""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import date
from typing import TypedDict, cast

from research_system.contracts.report_sources import HoldingReportSource
from research_system.strategies.backtesting.adapters import (
    ExchangeExecutionAdapter,
    OTCExecutionAdapter,
)
from research_system.strategies.backtesting.benchmarks import (
    buy_hold_benchmark,
    category_benchmark,
    index_benchmark,
    static_holdings_benchmark,
)
from research_system.strategies.backtesting.inputs import (
    BacktestInputs,
    ModeResult,
    build_report_schedule,
    holding_name,
)
from research_system.strategies.backtesting.instruments import (
    AssetType,
    InstrumentResolver,
    TradableInstrument,
)
from research_system.strategies.backtesting.market_data_gateway import (
    MarketBar,
    MarketDataGateway,
)
from research_system.strategies.backtesting.portfolio_ledger import (
    run_exchange_single_asset,
    run_holdings_portfolio,
    run_otc_single_asset,
)
from research_system.strategies.backtesting.signal_core import TechnicalSignalCore
from research_system.strategies.contracts import StrategyDocumentV1
from research_system.strategies.errors import StrategyConflict
from research_system.strategies.trading_calendar import trading_dates


class _FundSource(TypedDict):
    report_as_of: date
    source: dict[str, object]


@dataclass(frozen=True)
class TechnicalBacktest:
    inputs: BacktestInputs
    market_data_gateway: MarketDataGateway
    signal_core: TechnicalSignalCore
    fund_signals: Sequence[dict[str, object]]
    benchmark_config: Mapping[str, object]
    market_hashes: dict[str, str]
    control: Callable[[], None]

    def run_fund_only(self) -> ModeResult:
        inputs = self.inputs
        document = cast(StrategyDocumentV1, inputs.document)
        fund_sources: list[_FundSource] = [
            {
                "report_as_of": report.as_of_date,
                "source": next(
                    (
                        HoldingReportSource.from_db(node.source_json).public_payload()
                        for node in inputs.nodes_by_report[report.id]
                        if node.node_type == "fund_report"
                    ),
                    {},
                ),
            }
            for report in inputs.reports
        ]
        latest_fund_payload = next(
            (entry["source"] for entry in reversed(fund_sources) if entry["source"]),
            {},
        )
        instrument = InstrumentResolver.resolve_fund(
            latest_fund_payload,
            code=inputs.assignment.fund_code,
            name=inputs.assignment.fund_name,
        )
        series = self.market_data_gateway.get_series(
            instrument,
            start_date=inputs.warmup_start,
            end_date=inputs.end_date,
            as_of_date=inputs.end_date,
            fund_sources=fund_sources,
        )
        self.control()
        bars = list(series.bars)
        self.market_hashes[instrument.instrument_id] = series.content_hash
        events = self.signal_core.events(
            instrument=instrument,
            bars=bars,
            signals=self.fund_signals,
            fast_period=document.execution.fast_period,
            slow_period=document.execution.slow_period,
        )
        self.control()
        if instrument.asset_type == AssetType.OTC_FUND:
            ledger = run_otc_single_asset(
                instrument=instrument,
                bars=bars,
                events=events,
                fund_signals=self.fund_signals,
                adapter=OTCExecutionAdapter.from_document(document),
                initial_cash=inputs.initial_cash,
                start_date=inputs.start_date,
                end_date=inputs.end_date,
            )
        else:
            ledger = run_exchange_single_asset(
                instrument=instrument,
                bars=bars,
                events=events,
                adapter=ExchangeExecutionAdapter.exchange_fund(document),
                initial_cash=inputs.initial_cash,
                start_date=inputs.start_date,
                end_date=inputs.end_date,
            )
        return ModeResult(
            ledger=ledger,
            benchmarks=self._fund_benchmarks(latest_fund_payload, bars),
            instruments=[instrument.payload()],
        )

    def _fund_benchmarks(
        self, latest_fund_payload: Mapping[str, object], bars: Sequence[MarketBar]
    ) -> dict[str, dict[str, object]]:
        inputs = self.inputs
        benchmarks: dict[str, dict[str, object]] = {}
        if self.benchmark_config.get("fund_buy_and_hold", True):
            benchmarks["fund_buy_and_hold"] = buy_hold_benchmark(
                bars,
                inputs.start_date,
                inputs.end_date,
            )
        if self.benchmark_config.get("category_index"):
            category_code, category_name = category_benchmark(latest_fund_payload)
            benchmarks["category_index"] = (
                index_benchmark(
                    self.market_data_gateway,
                    code=category_code,
                    name=category_name,
                    start_date=inputs.start_date,
                    end_date=inputs.end_date,
                    market_hashes=self.market_hashes,
                )
                if category_code
                else {
                    "status": "unavailable",
                    "reason": "category_index_code_unavailable",
                }
            )
        if self.benchmark_config.get("hs300"):
            benchmarks["hs300"] = index_benchmark(
                self.market_data_gateway,
                code="000300",
                name="沪深300",
                start_date=inputs.start_date,
                end_date=inputs.end_date,
                market_hashes=self.market_hashes,
            )
        return benchmarks

    def run_holdings(self, signal_payloads: Sequence[dict[str, object]]) -> ModeResult:
        inputs = self.inputs
        document = cast(StrategyDocumentV1, inputs.document)
        report_schedule = build_report_schedule(inputs.reports, inputs.nodes_by_report)
        symbols = sorted(
            {
                symbol
                for report in report_schedule
                for symbol in cast(dict[str, float], report["target_weights"])
            }
        )
        instruments = {
            symbol: InstrumentResolver.resolve_stock(
                symbol,
                holding_name(symbol, inputs.nodes_by_report),
            )
            for symbol in symbols
        }
        stock_signals = {
            symbol: [
                row
                for row in signal_payloads
                if row["kind"] == "holding_stock" and row["subject_code"] == symbol
            ]
            for symbol in symbols
        }
        bars_by_symbol, events_by_symbol = self._holding_events(instruments, stock_signals, document)
        ledger = run_holdings_portfolio(
            instruments=instruments,
            bars_by_symbol=bars_by_symbol,
            events_by_symbol=events_by_symbol,
            stock_signals=stock_signals,
            fund_signals=self.fund_signals,
            report_schedule=report_schedule,
            adapter=ExchangeExecutionAdapter.stock(document),
            initial_cash=inputs.initial_cash,
            start_date=inputs.start_date,
            end_date=inputs.end_date,
            max_single_stock_pct=document.execution.max_single_stock_pct,
            drift_pct_points=document.execution.rebalance_drift_pct_points,
            fallback_trading_days=trading_dates(inputs.start_date, inputs.end_date),
        )
        self.control()
        benchmarks: dict[str, dict[str, object]] = {}
        if self.benchmark_config.get("initial_disclosed_weights_static", True):
            benchmarks["initial_disclosed_weights_static"] = static_holdings_benchmark(
                report_schedule,
                bars_by_symbol,
                inputs.start_date,
                inputs.end_date,
            )
        if self.benchmark_config.get("hs300", True):
            benchmarks["hs300"] = index_benchmark(
                self.market_data_gateway,
                code="000300",
                name="沪深300",
                start_date=inputs.start_date,
                end_date=inputs.end_date,
                market_hashes=self.market_hashes,
            )
        return ModeResult(
            ledger=ledger,
            benchmarks=benchmarks,
            instruments=[value.payload() for value in instruments.values()],
        )

    def _holding_events(
        self,
        instruments: Mapping[str, TradableInstrument],
        stock_signals: Mapping[str, Sequence[dict[str, object]]],
        document: StrategyDocumentV1,
    ) -> tuple[dict[str, list[MarketBar]], dict[str, list[dict[str, object]]]]:
        inputs = self.inputs
        bars_by_symbol: dict[str, list[MarketBar]] = {}
        events_by_symbol: dict[str, list[dict[str, object]]] = {}
        for symbol, instrument in instruments.items():
            self.control()
            if not stock_signals[symbol]:
                raise StrategyConflict(
                    "holding_signal_missing",
                    f"持仓 {symbol} 缺少可追溯个股信号",
                )
            series = self.market_data_gateway.get_series(
                instrument,
                start_date=inputs.warmup_start,
                end_date=inputs.end_date,
                as_of_date=inputs.end_date,
            )
            bars_by_symbol[symbol] = list(series.bars)
            self.market_hashes[instrument.instrument_id] = series.content_hash
            events_by_symbol[symbol] = self.signal_core.events(
                instrument=instrument,
                bars=bars_by_symbol[symbol],
                signals=stock_signals[symbol],
                fast_period=document.execution.fast_period,
                slow_period=document.execution.slow_period,
            )
            self.control()
        return bars_by_symbol, events_by_symbol
