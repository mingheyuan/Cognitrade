"""Inputs and results shared by the three backtest execution modes."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, timedelta
from typing import NotRequired, TypedDict, cast

from research_system.strategies.contracts import (
    BacktestMode,
    StrategyDocument,
    StrategyDocumentV1,
    is_report_conditions,
)
from research_system.strategies.models import (
    DailyReportNode,
    DailyReportSet,
    Strategy,
    StrategyAssignment,
    StrategyVersion,
    TradeSignal,
)


class ModeRequest(TypedDict):
    initial_cash: float | str
    market_data_manifest_hash: NotRequired[str | None]


@dataclass(frozen=True)
class BacktestInputs:
    request: ModeRequest
    start_date: date
    end_date: date
    mode: BacktestMode
    strategy: Strategy
    version: StrategyVersion
    assignment: StrategyAssignment
    document: StrategyDocument
    signals: list[TradeSignal]
    reports: list[DailyReportSet]
    nodes_by_report: dict[str, list[DailyReportNode]]

    @property
    def initial_cash(self) -> float:
        return float(self.request["initial_cash"])

    @property
    def warmup_start(self) -> date:
        if is_report_conditions(self.document):
            return self.start_date
        document = cast(StrategyDocumentV1, self.document)
        return self.start_date - timedelta(days=document.execution.slow_period * 3)


@dataclass(frozen=True)
class ModeResult:
    ledger: dict[str, object]
    benchmarks: dict[str, dict[str, object]]
    instruments: list[dict[str, object]]


def build_report_schedule(
    reports: list[DailyReportSet],
    nodes_by_report: dict[str, list[DailyReportNode]],
    *,
    include_unavailable: bool = False,
) -> list[dict[str, object]]:
    rows: list[dict[str, object]] = []
    for report in reports:
        targets: dict[str, float] = {}
        for node in nodes_by_report[report.id]:
            if node.node_type != "holding_uzi" or (
                not include_unavailable and node.status != "completed"
            ):
                continue
            # Report replay uses disclosed weights. The technical model uses
            # the disclosed weight for both zero and missing effective weights.
            weight = (
                node.disclosed_weight_pct
                if include_unavailable
                else (node.effective_weight_pct or node.disclosed_weight_pct)
            )
            targets[node.subject_code] = max(0.0, float(weight or 0.0)) / 100.0
        rows.append(
            {
                "id": report.id,
                "as_of_date": report.as_of_date.isoformat(),
                "effective_date": report.effective_date.isoformat(),
                "revision": report.revision,
                "target_weights": targets,
            }
        )
    return rows


def holding_name(symbol: str, nodes_by_report: dict[str, list[DailyReportNode]]) -> str:
    for nodes in reversed(list(nodes_by_report.values())):
        for node in nodes:
            if node.subject_code == symbol and node.subject_name:
                return node.subject_name
    return symbol
