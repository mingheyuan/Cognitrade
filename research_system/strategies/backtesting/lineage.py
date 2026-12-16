"""Signal selection and the audit trail linking each fill to its reports."""

from __future__ import annotations

from collections.abc import Iterable, Sequence
from datetime import date
from typing import Any, NotRequired, TypedDict, cast

from sqlalchemy import select
from sqlalchemy.orm import Session

from research_system.contracts.execution_plan import ExecutionPlan
from research_system.strategies.backtesting.report_condition_ledger import select_signal
from research_system.strategies.contracts import BacktestMode
from research_system.strategies.errors import StrategyDomainError
from research_system.strategies.models import (
    DailyReportSet,
    Strategy,
    StrategyAssignment,
    StrategyVersion,
    TradeSignal,
)

FINAL_REPORT_STATUSES = ("final", "final_partial")


class TracedTrade(TypedDict):
    date: str
    signal_ids: list[str]
    technical_reason: NotRequired[str | None]


class LineageLink(TypedDict):
    signal_id: str
    trading_date: date
    usage_reason: str


def prune_dominated_signals(signals: list[TradeSignal]) -> list[TradeSignal]:
    groups: dict[tuple[str, date], list[TradeSignal]] = {}
    for row in signals:
        groups.setdefault((row.subject_code, row.as_of_date), []).append(row)
    return [
        row
        for row in signals
        if not any(
            other.revision > row.revision and other.effective_from <= row.effective_from
            for other in groups[(row.subject_code, row.as_of_date)]
        )
    ]


def select_backtest_signals(
    session: Session,
    *,
    assignment: StrategyAssignment,
    version: StrategyVersion,
    start_date: date,
    end_date: date,
    native_conditions: bool,
    preflight: bool = False,
) -> list[TradeSignal]:
    # Coverage and NAV include reports through the last day, even when they take effect later.
    query = (
        select(TradeSignal)
        .join(DailyReportSet, DailyReportSet.id == TradeSignal.source_report_set_id)
        .where(
            TradeSignal.tenant_id == assignment.tenant_id,
            TradeSignal.user_id == assignment.user_id,
            TradeSignal.assignment_id == assignment.id,
            TradeSignal.strategy_version_id == version.id,
            TradeSignal.as_of_date <= end_date,
            DailyReportSet.status.in_(FINAL_REPORT_STATUSES),
        )
        .order_by(TradeSignal.effective_from, TradeSignal.revision)
    )
    single_stock = assignment.mode == BacktestMode.SINGLE_STOCK.value
    if single_stock:
        query = query.where(TradeSignal.subject_code == assignment.fund_code.split(".")[0])
    if native_conditions or single_stock:
        query = query.where(
            TradeSignal.kind == "holding_stock", TradeSignal.expires_after >= start_date
        )
    elif preflight:
        query = query.where(TradeSignal.kind == "fund")
    return prune_dominated_signals(list(session.scalars(query)))


def signal_payload(row: TradeSignal) -> dict[str, object]:
    return {
        "id": row.id,
        "kind": row.kind,
        "subject_code": row.subject_code,
        "state": row.state,
        "as_of_date": row.as_of_date.isoformat(),
        "revision": row.revision,
        "effective_from": row.effective_from.isoformat(),
        "expires_after": row.expires_after.isoformat() if row.expires_after else None,
        "source_report_set_id": row.source_report_set_id,
        "execution_plan": ExecutionPlan.parse_optional(row.execution_plan_json),
    }


def native_plan_readiness(signals: list[dict[str, Any]], expected: list[date]) -> dict[str, Any]:
    """Executable WATCH plans are valid inputs; BLOCKED plans are not cash signals.

    This projection never removes blocked stocks from the market-data universe.
    Coverage follows the latest report per stock/day, like the replay ledger,
    so an older executable plan cannot hide its blocked replacement.
    """
    blockers = []
    executable_ids = set()
    by_symbol: dict[str, list[dict[str, Any]]] = {}
    for signal in signals:
        by_symbol.setdefault(signal["subject_code"], []).append(signal)
        plan = ExecutionPlan.parse_optional(signal.get("execution_plan"))
        if plan is None or not plan.model_fields_set:
            reasons = [
                "native_execution_plan_missing",
                "report_plan_not_executable",
                "report_reference_price_unverified",
            ]
        else:
            reasons = list(plan.errors)
            if plan.executable is not True:
                reasons.append("report_plan_not_executable")
            if plan.price_basis_verified is not True:
                reasons.append("report_reference_price_unverified")
        if signal.get("state") == "BLOCKED":
            reasons.append("report_signal_blocked")
        if reasons:
            blockers.append(
                {
                    "symbol": signal["subject_code"],
                    "signal_id": signal["id"],
                    "source_report_set_id": signal.get("source_report_set_id"),
                    "reasons": list(dict.fromkeys(reasons)),
                    "suggested_collection": plan.suggested_collection if plan is not None else None,
                }
            )
        else:
            executable_ids.add(signal["id"])
    covered_dates = []
    for day in expected:
        day_text = day.isoformat()
        latest = [select_signal(rows, day_text) for rows in by_symbol.values()]
        if any(
            row and row["id"] in executable_ids and day_text <= str(row.get("expires_after") or "")
            for row in latest
        ):
            covered_dates.append(day)
    return {
        "executable_plan_count": len(executable_ids),
        "blocked_plan_count": len(blockers),
        "executable_plan_coverage": len(covered_dates) / max(1, len(expected)),
        "executable_plan_covered_dates": covered_dates,
        "executable_plan_uncovered_dates": [day for day in expected if day not in covered_dates],
        "report_plan_blockers": blockers,
    }


def enrich_trade_lineage(
    trades: Sequence[dict[str, object]],
    *,
    strategy: Strategy,
    version: StrategyVersion,
    assignment: StrategyAssignment,
    signals: list[TradeSignal],
    report_ids: set[str],
) -> Sequence[TracedTrade]:
    signal_index = {row.id: row for row in signals}
    for trade in trades:
        ids = cast(Iterable[object] | None, trade.get("signal_ids"))
        if not ids:
            primary = trade.get("signal_id")
            ids = (primary,) if primary else ()
        signal_ids = list(dict.fromkeys(str(value) for value in ids if value))
        if not signal_ids:
            raise StrategyDomainError(
                "backtest_trade_lineage_missing",
                "存在无法追溯到交易信号的成交",
                status_code=500,
            )
        unknown = [signal_id for signal_id in signal_ids if signal_id not in signal_index]
        if unknown:
            raise StrategyDomainError(
                "backtest_trade_signal_unknown",
                "成交引用了本次回测输入之外的交易信号",
                status_code=500,
                details={"signal_ids": unknown},
            )
        lineage = [
            {
                "signal_id": signal_id,
                "strategy_version_id": signal_index[signal_id].strategy_version_id,
                "source_report_set_id": signal_index[signal_id].source_report_set_id,
                "kind": signal_index[signal_id].kind,
                "subject_code": signal_index[signal_id].subject_code,
            }
            for signal_id in signal_ids
        ]
        signal_report_ids = [str(row["source_report_set_id"]) for row in lineage]
        report = trade.get("source_report_set_id")
        execution_report_id = str(report) if report else None
        if execution_report_id and execution_report_id not in report_ids:
            raise StrategyDomainError(
                "backtest_trade_report_unknown",
                "成交引用了本次回测输入之外的日报",
                status_code=500,
                details={"report_set_id": execution_report_id},
            )
        source_report_ids = list(
            dict.fromkeys(value for value in [execution_report_id, *signal_report_ids] if value)
        )
        trade.update(
            {
                "strategy_id": strategy.id,
                "strategy_version_id": version.id,
                "strategy_content_hash": version.content_hash,
                "assignment_id": assignment.id,
                "signal_id": signal_ids[0],
                "signal_ids": signal_ids,
                "signal_lineage": lineage,
                "source_report_set_id": source_report_ids[0],
                "source_report_set_ids": source_report_ids,
            }
        )
    # Every trade now has a nonempty, ordered list of known signal IDs.
    return cast(Sequence[TracedTrade], trades)


def lineage_links(trades: Sequence[TracedTrade]) -> list[LineageLink]:
    links: dict[tuple[str, str], LineageLink] = {}
    for trade in trades:
        for signal_id in trade["signal_ids"]:
            key = (signal_id, trade["date"])
            links[key] = {
                "signal_id": signal_id,
                "trading_date": date.fromisoformat(trade["date"]),
                "usage_reason": str(trade.get("technical_reason") or "strategy_execution")[:128],
            }
    return list(links.values())
