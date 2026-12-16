"""Prices, benchmarks and provenance for frozen report-condition replay."""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import date
from typing import NotRequired, TypedDict, cast

from research_system.contracts.execution_plan import ExecutionPlan
from research_system.strategies.backtesting.benchmarks import (
    buy_hold_benchmark,
    static_holdings_benchmark,
)
from research_system.strategies.backtesting.inputs import BacktestInputs, holding_name
from research_system.strategies.backtesting.instruments import (
    InstrumentResolver,
    TradableInstrument,
)
from research_system.strategies.backtesting.lineage import native_plan_readiness
from research_system.strategies.backtesting.market_data_gateway import (
    FrozenSeriesLoader,
    MarketBar,
    MarketSeries,
)
from research_system.strategies.backtesting.result_store import (
    ContentAddressedResultStore,
    StoredObject,
)
from research_system.strategies.errors import StrategyConflict, StrategyDomainError
from research_system.strategies.models import StrategyAssignment
from research_system.strategies.trading_calendar import trading_dates


class _Observation(TypedDict):
    instrument: dict[str, object]
    bars: list[MarketBar]
    content_hash: str
    source: dict[str, object]
    degraded_reasons: NotRequired[list[str] | None]


class ReplayManifest(TypedDict):
    observations: dict[str, _Observation]
    benchmark_failures: NotRequired[dict[str, dict[str, object]]]


def _resolve_report_instruments(inputs: BacktestInputs) -> dict[str, TradableInstrument]:
    symbols = sorted(
        {
            node.subject_code
            for nodes in inputs.nodes_by_report.values()
            for node in nodes
            if node.node_type == "holding_uzi"
        }
    )
    return {
        symbol: InstrumentResolver.resolve_stock(
            symbol.split(".")[0], holding_name(symbol, inputs.nodes_by_report)
        )
        for symbol in symbols
    }


@dataclass(frozen=True)
class ReportSignals:
    instruments: dict[str, TradableInstrument]
    by_symbol: dict[str, list[dict[str, object]]]
    readiness: dict[str, object]
    price_basis_date: date
    plans: list[tuple[str, ExecutionPlan]]


def prepare_report_signals(
    inputs: BacktestInputs, signal_payloads: Sequence[dict[str, object]]
) -> ReportSignals:
    instruments = _resolve_report_instruments(inputs)
    stock_signals = {
        symbol: [
            row
            for row in signal_payloads
            if row["kind"] == "holding_stock" and row["subject_code"] == symbol
        ]
        for symbol in instruments
    }
    # Recheck queued/recovered jobs as well: old preflight success must not
    # turn ten blocked plans into a seemingly valid all-cash replay.
    plan_readiness = native_plan_readiness(
        [row for rows in stock_signals.values() for row in rows],
        trading_dates(inputs.start_date, inputs.end_date),
    )
    if not plan_readiness["executable_plan_covered_dates"]:
        raise StrategyConflict(
            "backtest_report_plans_blocked",
            "区间内没有可执行报告计划；这不是合法零成交",
            details={
                "report_plan_blockers": plan_readiness["report_plan_blockers"],
                "executable_plan_coverage": plan_readiness["executable_plan_coverage"],
            },
        )
    price_basis_date = min([inputs.start_date, *(row.as_of_date for row in inputs.signals)])
    plans = []
    for rows in stock_signals.values():
        for row in rows:
            plan = cast(ExecutionPlan | None, row["execution_plan"])
            if plan is None or not plan.model_fields_set:
                raise StrategyConflict(
                    "native_execution_plan_missing", "原生回放需要冻结的报告条件，不能使用旧四态信号"
                )
            plans.append((cast(str, row["id"]), plan))
    return ReportSignals(instruments, stock_signals, plan_readiness, price_basis_date, plans)


def _parse_action_period(source: Mapping[str, object]) -> tuple[date, date] | None:
    coverage = cast(Mapping[str, object] | None, source.get("corporate_action_coverage"))
    if not coverage or coverage.get("verified") is not True:
        return None
    period: tuple[date, date] | None
    try:
        period = (
            date.fromisoformat(str(coverage.get("start"))),
            date.fromisoformat(str(coverage.get("end"))),
        )
    except (TypeError, ValueError):
        # Unreadable coverage cannot verify corporate actions in this period.
        period = None
    return period


def validate_report_price_basis(source: Mapping[str, object], start: date, end: date) -> None:
    if (
        source.get("adjustment") != "raw"
        or source.get("currency") != "CNY"
        or source.get("price_unit") != "per_share"
    ):
        raise StrategyConflict(
            "report_price_basis_mismatch", "原生人民币每股价位必须使用已核实的未复权 CNY 行情"
        )
    # Dependency-injected test data must identify itself, never masquerade as
    # audited production observations in a frozen replay manifest.
    if source.get("evidence_mode") == "fixture":
        return
    period = _parse_action_period(source)
    sessions = trading_dates(start, end)
    if period is None or period[0] > start or not sessions or period[1] < sessions[-1]:
        raise StrategyConflict(
            "report_price_action_coverage_unverified",
            "缺少报告定价日至回测结束日的公司行动/复权查询证明，不能假定未发生除权",
            details={
                "required_price_basis_range": {"start": start.isoformat(), "end": end.isoformat()},
                "snapshot_id": source.get("snapshot_id"),
            },
        )


def _parse_observation(instrument: TradableInstrument, manifest: ReplayManifest) -> MarketSeries:
    observation = manifest["observations"].get(instrument.instrument_id)
    if not observation:
        raise StrategyConflict(
            "market_manifest_symbol_missing",
            "冻结行情清单不含所需证券，不能联网补取",
            details={"symbol": instrument.code},
        )
    if observation.get("instrument", {}).get("instrument_id") != instrument.instrument_id:
        raise StrategyConflict("market_manifest_instrument_mismatch", "冻结行情证券身份不一致")
    return MarketSeries(
        instrument,
        tuple(observation["bars"]),
        observation["content_hash"],
        observation["source"],
        tuple(observation.get("degraded_reasons") or []),
    )


@dataclass
class FrozenReportPrices:
    start: date
    end: date
    price_basis_date: date
    manifest: ReplayManifest | None
    loader: FrozenSeriesLoader | None
    control: Callable[[], None]
    market_hashes: dict[str, str]
    observations: dict[str, dict[str, object]] = field(default_factory=dict, init=False)
    benchmark_failures: dict[str, dict[str, object]] = field(default_factory=dict, init=False)

    def bars_for(self, instrument: TradableInstrument) -> list[MarketBar]:
        self.control()
        if self.manifest is not None:
            series = _parse_observation(instrument, self.manifest)
        else:
            # The gateway is required when there is no manifest.
            series = cast(FrozenSeriesLoader, self.loader)(
                instrument,
                start_date=self.price_basis_date,
                end_date=self.end,
                as_of_date=self.end,
            )
        validate_report_price_basis(series.source, self.price_basis_date, self.end)
        self.market_hashes[instrument.instrument_id] = series.content_hash
        self.observations[instrument.instrument_id] = series.payload()
        return list(series.bars)

    def benchmarks(
        self,
        benchmark_config: Mapping[str, object],
        schedule: Sequence[Mapping[str, object]],
        bars: Mapping[str, Sequence[MarketBar]],
    ) -> dict[str, dict[str, object]]:
        benchmarks: dict[str, dict[str, object]] = {}
        if benchmark_config.get("initial_disclosed_weights_static", True):
            benchmarks["initial_disclosed_weights_static"] = static_holdings_benchmark(
                schedule,
                bars,
                self.start,
                self.end,
            )
        requested_indexes = []
        if benchmark_config.get("hs300", True):
            requested_indexes.append(("hs300", "000300", "沪深300"))
        if benchmark_config.get("custom_code"):
            requested_indexes.append(
                (
                    "custom",
                    str(benchmark_config["custom_code"]),
                    str(benchmark_config.get("custom_name") or "自定义基准"),
                )
            )
        for key, code, name in requested_indexes:
            if self.manifest is not None and key in self.manifest.get("benchmark_failures", {}):
                benchmarks[key] = self.manifest["benchmark_failures"][key]
                self.benchmark_failures[key] = benchmarks[key]
                continue
            try:
                benchmark_bars = self.bars_for(InstrumentResolver.resolve_index(code, name))
                if benchmark_bars and benchmark_bars[0].get("open") is None:
                    raise StrategyConflict("benchmark_open_unavailable", "基准首日缺少真实开盘价")
                benchmarks[key] = buy_hold_benchmark(benchmark_bars, self.start, self.end)
            except StrategyDomainError as exc:
                benchmarks[key] = {"status": "unavailable", "reason": exc.code, "details": exc.details}
                self.benchmark_failures[key] = benchmarks[key]
        return benchmarks

    def store_manifest(
        self, store: ContentAddressedResultStore, assignment: StrategyAssignment
    ) -> StoredObject:
        return store.put_json(
            {
                "schema_version": "1",
                "purpose": "report_condition_backtest_prices",
                "tenant_id": assignment.tenant_id,
                "user_id": assignment.user_id,
                "period": {"start": self.start, "end": self.end},
                "observations": self.observations,
                "benchmark_failures": self.benchmark_failures,
            }
        )
