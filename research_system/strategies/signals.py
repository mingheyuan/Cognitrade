from __future__ import annotations

import math
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import date
from typing import TypedDict

from sqlalchemy import select
from sqlalchemy.orm import Session

from research_system.common import hashing
from research_system.common.numbers import parse_python_float
from research_system.contracts.execution_plan import ExecutionPlan
from research_system.contracts.report_sources import HoldingReportSource
from research_system.strategies.contracts import (
    BacktestMode,
    SignalState,
    StrategyDocument,
    StrategyDocumentV1,
    StrategyDocumentV2,
    is_report_conditions,
    parse_strategy_document,
    strategy_content_hash,
)
from research_system.strategies.database import StrategyDatabase
from research_system.strategies.errors import StrategyConflict, StrategyDomainError
from research_system.strategies.factors import (
    CompositePayload,
    WeightedStockFactors,
    composite_fund_score,
    extract_uzi_score,
    summarize_uzi_factor_collection,
)
from research_system.strategies.models import (
    DailyReportNode,
    DailyReportSet,
    FactorSnapshot,
    Strategy,
    StrategyAssignment,
    StrategyDraft,
    StrategyVersion,
    TradeSignal,
)
from research_system.strategies.report_conditions import (
    HoldingSignalValues,
    SignalValues,
    report_condition_calculation,
)
from research_system.strategies.repository import StrategyRepository
from research_system.strategies.service import OwnerScope
from research_system.strategies.trading_calendar import (
    add_trading_days,
    trading_day_distance,
)

_HARD_GAPS = {
    "point_in_time_unverified",
    "point_in_time_violation",
    "fund_symbol_mismatch",
    "report_symbol_mismatch",
    "report_schema_invalid",
    "report_not_allowed",
    "critical_issue",
    "critical_issues_present",
    "fund_report_missing",
}


@dataclass(frozen=True)
class _PreviewVersion:
    id: str
    content_hash: str


class _ScoredHolding(HoldingSignalValues):
    source_node_id: str
    source_artifact_id: str | None
    report_set_id: str


class _ReportCalculation(TypedDict):
    fund_signal: None
    composite: None
    stock_signals: list[HoldingSignalValues]


class _FundCalculation(TypedDict):
    composite: CompositePayload
    holding_factors: list[WeightedStockFactors]
    fund_signal: SignalValues
    stock_signals: list[_ScoredHolding]


@dataclass(frozen=True)
class _SignalWriter:
    session: Session
    scope: OwnerScope
    assignment: StrategyAssignment
    version: StrategyVersion
    report_set: DailyReportSet
    valid_days: int

    def persist_stocks(self, stocks: Iterable[HoldingSignalValues]) -> list[TradeSignal]:
        return [self.persist("holding_stock", stock["subject_code"], stock, None) for stock in stocks]

    def persist(
        self, kind: str, subject_code: str, calculation: SignalValues, factor_snapshot_id: str | None
    ) -> TradeSignal:
        session, scope, assignment = self.session, self.scope, self.assignment
        report_set, version = self.report_set, self.version
        content = {
            "tenant_id": scope.tenant_id,
            "user_id": scope.user_id,
            "kind": kind,
            "subject_code": subject_code,
            "strategy_version_id": version.id,
            "strategy_content_hash": version.content_hash,
            "assignment_id": assignment.id,
            "report_set_id": report_set.id,
            "report_revision": report_set.revision,
            "as_of_date": report_set.as_of_date.isoformat(),
            "calculation": calculation,
        }
        content_hash = hashing.content_hash(content)
        existing = session.scalar(select(TradeSignal).where(TradeSignal.content_hash == content_hash))
        if existing is not None:
            return existing
        same_revision = session.scalar(
            select(TradeSignal).where(
                TradeSignal.tenant_id == scope.tenant_id,
                TradeSignal.user_id == scope.user_id,
                TradeSignal.assignment_id == assignment.id,
                TradeSignal.kind == kind,
                TradeSignal.subject_code == subject_code,
                TradeSignal.strategy_version_id == version.id,
                TradeSignal.as_of_date == report_set.as_of_date,
                TradeSignal.revision == report_set.revision,
            )
        )
        if same_revision is not None:
            raise StrategyConflict(
                "immutable_signal_revision_conflict",
                "同一日报修订版已生成不同信号；必须创建新的日报 revision",
            )
        plan = ExecutionPlan.parse_optional(calculation.get("execution_plan"))
        row = TradeSignal(
            tenant_id=scope.tenant_id,
            user_id=scope.user_id,
            kind=kind,
            subject_code=subject_code,
            strategy_version_id=version.id,
            assignment_id=assignment.id,
            as_of_date=report_set.as_of_date,
            revision=report_set.revision,
            state=str(calculation["state"]),
            execution_plan_json=plan.to_db() if plan is not None else None,
            score_lower_bound=float(calculation["score_lower_bound"]),
            score_upper_bound=float(calculation["score_upper_bound"]),
            confidence=float(calculation["confidence"]),
            coverage=float(calculation["coverage"]),
            reasons_json=list(calculation["reasons"]),
            factor_snapshot_id=factor_snapshot_id,
            source_report_set_id=report_set.id,
            effective_from=report_set.effective_date,
            expires_after=add_trading_days(report_set.effective_date, self.valid_days),
            content_hash=content_hash,
        )
        session.add(row)
        session.flush()
        return row


class SignalEngineService:
    def __init__(self, database: StrategyDatabase) -> None:
        self.database = database
        self.repository = StrategyRepository()

    def recompute(
        self,
        scope: OwnerScope,
        *,
        assignment_id: str,
        report_set_id: str,
        strategy_version_id: str | None = None,
    ) -> dict[str, object]:
        with self.database.session() as session:
            assignment, report_set = self._settled_report(session, scope, assignment_id, report_set_id)
            if strategy_version_id is None:
                self._activate_pending(assignment, report_set.effective_date)
            version = self._version_for_assignment(
                session,
                assignment,
                strategy_version_id or assignment.active_version_id,
            )
            document = parse_strategy_document(version.document_json)
            nodes = self.repository.list_report_nodes(session, report_set.id)
            identity = self._identity(assignment, version, report_set)
            if isinstance(document, StrategyDocumentV2) or assignment.mode == BacktestMode.SINGLE_STOCK.value:
                stocks = self._report_signals(report_set, nodes, document)
                writer = _SignalWriter(
                    session,
                    scope,
                    assignment,
                    version,
                    report_set,
                    document.report_signal.entry_valid_trading_days - 1
                    if isinstance(document, StrategyDocumentV2)
                    else document.signal_thresholds.missing_report_carry_days,
                )
                saved = writer.persist_stocks(stocks)
                session.flush()
                return {
                    **identity,
                    **({"signal_model": document.report_signal.model} if is_report_conditions(document) else {}),
                    "fund_signal": None,
                    "factor_snapshot": None,
                    "holding_signals": [self._signal_payload(stock) for stock in saved],
                }

            result = self._calculate_fund(report_set, nodes, document)
            factor_snapshot = self._factor_snapshot(
                session, report_set=report_set, document=document, result=result
            )
            writer = _SignalWriter(
                session,
                scope,
                assignment,
                version,
                report_set,
                document.signal_thresholds.missing_report_carry_days,
            )
            fund_signal = writer.persist(
                "fund", report_set.fund_code, result["fund_signal"], factor_snapshot.id
            )
            inputs = document.report_inputs
            saved = []
            if (
                inputs.independent_holding_signals_enabled
                or BacktestMode.HOLDINGS_PORTFOLIO in inputs.enabled_backtest_modes
            ):
                saved = writer.persist_stocks(result["stock_signals"])
            session.flush()
            return {
                **identity,
                "fund_signal": self._signal_payload(fund_signal),
                "holding_signals": [self._signal_payload(signal) for signal in saved],
                "factor_snapshot": self._factor_payload(factor_snapshot),
            }

    @staticmethod
    def _identity(
        assignment: StrategyAssignment,
        version: StrategyVersion | _PreviewVersion,
        report_set: DailyReportSet,
    ) -> dict[str, str]:
        return {
            "assignment_id": assignment.id,
            "strategy_version_id": version.id,
            "strategy_content_hash": version.content_hash,
            "report_set_id": report_set.id,
        }

    def _require_assignment(
        self,
        session: Session,
        scope: OwnerScope,
        assignment_id: str,
    ) -> StrategyAssignment:
        assignment = self.repository.get_assignment(
            session,
            assignment_id,
            tenant_id=scope.tenant_id,
            user_id=scope.user_id,
        )
        if assignment is None:
            raise StrategyDomainError("assignment_not_found", "未找到 Assignment", status_code=404)
        return assignment

    def _settled_report(
        self,
        session: Session,
        scope: OwnerScope,
        assignment_id: str,
        report_set_id: str,
    ) -> tuple[StrategyAssignment, DailyReportSet]:
        assignment = self._require_assignment(session, scope, assignment_id)
        report_set = self.repository.get_report_set(
            session,
            report_set_id,
            tenant_id=scope.tenant_id,
            user_id=scope.user_id,
        )
        if report_set is None:
            raise StrategyDomainError("daily_report_set_not_found", "未找到日报版本", status_code=404)
        if report_set.fund_code != assignment.fund_code:
            raise StrategyConflict("assignment_report_fund_mismatch", "日报基金与 Assignment 不一致")
        if report_set.status not in {"final", "final_partial", "blocked"}:
            raise StrategyConflict("daily_report_not_final", "只有已结算日报可以生成交易信号")
        return assignment, report_set

    def preview(
        self,
        scope: OwnerScope,
        *,
        assignment_id: str,
        report_set_id: str,
        draft_strategy_id: str | None = None,
    ) -> dict[str, object]:
        with self.database.session() as session:
            assignment = self.repository.get_assignment(
                session,
                assignment_id,
                tenant_id=scope.tenant_id,
                user_id=scope.user_id,
            )
            report_set = self.repository.get_report_set(
                session,
                report_set_id,
                tenant_id=scope.tenant_id,
                user_id=scope.user_id,
            )
            if assignment is None or report_set is None:
                raise StrategyDomainError(
                    "signal_preview_source_not_found",
                    "预演所需 Assignment 或日报不存在",
                    status_code=404,
                )
            version = session.get(StrategyVersion, assignment.active_version_id)
            if version is None:
                raise StrategyDomainError(
                    "strategy_version_not_found", "策略版本不存在", status_code=409
                )
            preview_version: StrategyVersion | _PreviewVersion = version
            if draft_strategy_id is not None:
                strategy = session.scalar(
                    select(Strategy).where(
                        Strategy.id == draft_strategy_id,
                        Strategy.tenant_id == scope.tenant_id,
                        Strategy.user_id == scope.user_id,
                        Strategy.is_system_template.is_(False),
                    )
                )
                if strategy is None:
                    raise StrategyDomainError("strategy_not_found", "未找到待预演策略", status_code=404)
                if assignment.strategy_id != strategy.id:
                    raise StrategyConflict(
                        "assignment_strategy_mismatch", "Assignment 与待预演策略不一致"
                    )
                draft = session.get(StrategyDraft, strategy.id)
                if draft is None:
                    raise StrategyConflict("strategy_draft_missing", "策略当前没有可预演草稿")
                document = parse_strategy_document(draft.document_json)
                preview_version = _PreviewVersion(
                    id=f"draft:{strategy.id}:{draft.draft_revision}",
                    content_hash=strategy_content_hash(document),
                )
            else:
                document = parse_strategy_document(version.document_json)
            nodes = self.repository.list_report_nodes(session, report_set.id)
            result: _ReportCalculation | _FundCalculation
            if isinstance(document, StrategyDocumentV2) or assignment.mode == BacktestMode.SINGLE_STOCK.value:
                result = {
                    "fund_signal": None,
                    "composite": None,
                    "stock_signals": self._report_signals(report_set, nodes, document),
                }
            else:
                result = self._calculate_fund(report_set, nodes, document)
            return {
                "persisted": False,
                **self._identity(assignment, preview_version, report_set),
                **result,
            }

    def list_signals(
        self,
        scope: OwnerScope,
        *,
        assignment_id: str | None = None,
        subject_code: str | None = None,
        start_date: date | None = None,
        end_date: date | None = None,
    ) -> dict[str, object]:
        with self.database.session() as session:
            rows = self.repository.list_signals(
                session,
                tenant_id=scope.tenant_id,
                user_id=scope.user_id,
                assignment_id=assignment_id,
                subject_code=subject_code,
                start_date=start_date,
                end_date=end_date,
            )
            return {"signals": [self._signal_payload(row) for row in rows]}

    def get_signal(self, scope: OwnerScope, signal_id: str) -> dict[str, object]:
        with self.database.session() as session:
            row = session.scalar(
                select(TradeSignal).where(
                    TradeSignal.id == signal_id,
                    TradeSignal.tenant_id == scope.tenant_id,
                    TradeSignal.user_id == scope.user_id,
                )
            )
            if row is None:
                raise StrategyDomainError("trade_signal_not_found", "未找到交易信号", status_code=404)
            return self._signal_payload(row)

    def carry_forward(
        self,
        scope: OwnerScope,
        *,
        assignment_id: str,
        as_of_date: date,
        strategy_version_id: str | None = None,
    ) -> dict[str, object]:
        with self.database.session() as session:
            assignment = self._require_assignment(session, scope, assignment_id)
            version = self._version_for_assignment(
                session,
                assignment,
                strategy_version_id or assignment.active_version_id,
            )
            document = parse_strategy_document(version.document_json)
            if is_report_conditions(document):
                raise StrategyConflict(
                    "report_conditions_immutable_validity",
                    "原生报告条件按冻结有效期自然回放，缺日报不会创建新信号或延长入场许可",
                )
            previous, root = self._carry_sources(session, assignment, as_of_date)
            age = trading_day_distance(root.as_of_date, as_of_date)
            carry_days = document.signal_thresholds.missing_report_carry_days
            allowed = age <= carry_days
            state = root.state if allowed else SignalState.BLOCKED.value
            reasons = (
                [f"missing_daily_report_carry:{age}/{carry_days}"]
                if allowed
                else ["missing_daily_report_carry_expired"]
            )
            payload = {
                "tenant_id": scope.tenant_id,
                "user_id": scope.user_id,
                "assignment_id": assignment.id,
                "strategy_version_id": version.id,
                "as_of_date": as_of_date.isoformat(),
                "state": state,
                "source_signal_id": previous.id,
                "reasons": reasons,
            }
            content_hash = hashing.content_hash(payload)
            existing = session.scalar(
                select(TradeSignal).where(TradeSignal.content_hash == content_hash)
            )
            if existing is not None:
                return self._signal_payload(existing)
            signal = TradeSignal(
                tenant_id=scope.tenant_id,
                user_id=scope.user_id,
                kind="fund",
                subject_code=assignment.fund_code,
                strategy_version_id=version.id,
                assignment_id=assignment.id,
                as_of_date=as_of_date,
                revision=1,
                state=state,
                score_lower_bound=root.score_lower_bound,
                score_upper_bound=root.score_upper_bound,
                confidence=root.confidence if allowed else 0.0,
                coverage=root.coverage if allowed else 0.0,
                reasons_json=reasons,
                factor_snapshot_id=root.factor_snapshot_id,
                source_report_set_id=root.source_report_set_id,
                effective_from=add_trading_days(as_of_date, 1),
                expires_after=(root.expires_after or add_trading_days(root.effective_from, carry_days))
                if allowed
                else None,
                carried_from_signal_id=previous.id,
                content_hash=content_hash,
            )
            session.add(signal)
            session.flush()
            return self._signal_payload(signal)

    @staticmethod
    def _carry_sources(
        session: Session, assignment: StrategyAssignment, as_of_date: date
    ) -> tuple[TradeSignal, TradeSignal]:
        previous = session.scalar(
            select(TradeSignal)
            .where(
                TradeSignal.assignment_id == assignment.id,
                TradeSignal.kind == "fund",
                TradeSignal.subject_code == assignment.fund_code,
                TradeSignal.as_of_date < as_of_date,
            )
            .order_by(TradeSignal.as_of_date.desc())
            .limit(1)
        )
        if previous is None:
            raise StrategyConflict("carry_source_missing", "没有可沿用的历史信号")
        root = previous
        visited: set[str] = set()
        while root.carried_from_signal_id and root.id not in visited:
            visited.add(root.id)
            parent = session.get(TradeSignal, root.carried_from_signal_id)
            if parent is None:
                break
            root = parent
        return previous, root

    @staticmethod
    def _signal_inputs(
        nodes: list[DailyReportNode],
    ) -> tuple[
        DailyReportNode | None, HoldingReportSource | None,
        list[tuple[DailyReportNode, HoldingReportSource]], int | None,
    ]:
        fund_node = next((node for node in nodes if node.node_type == "fund_report"), None)
        holding_nodes = [
            (node, HoldingReportSource.from_db(node.source_json))
            for node in nodes
            if node.node_type == "holding_uzi"
        ]
        fund = HoldingReportSource.from_db(fund_node.source_json) if fund_node is not None else None
        disclosure_age_days = (
            _parse_report_count(fund.disclosure_age_days) if fund is not None else None
        )
        return fund_node, fund, holding_nodes, disclosure_age_days

    def _score_holdings(
        self, report_set: DailyReportSet, document: StrategyDocumentV1,
        holding_nodes: list[tuple[DailyReportNode, HoldingReportSource]],
        disclosure_age_days: int | None, hard_reasons: list[str],
    ) -> list[_ScoredHolding]:
        return [
            self._stock_calculation(
                node,
                source=source,
                document=document,
                report_set=report_set,
                disclosure_age_days=disclosure_age_days,
                parent_hard_reasons=hard_reasons,
            )
            for node, source in holding_nodes[: document.report_inputs.top_n]
        ]

    def _report_signals(
        self,
        report_set: DailyReportSet,
        nodes: list[DailyReportNode],
        document: StrategyDocument,
    ) -> list[HoldingSignalValues]:
        if isinstance(document, StrategyDocumentV1):
            fund_node, fund, holdings, age = self._signal_inputs(nodes)
            reasons = self._hard_reasons(report_set, fund_node, fund)
            return list(self._score_holdings(report_set, document, holdings, age, reasons))
        return [
            report_condition_calculation(node, report_set, document)
            for node in nodes
            if node.node_type == "holding_uzi"
        ]

    def _calculate_fund(
        self,
        report_set: DailyReportSet,
        nodes: list[DailyReportNode],
        document: StrategyDocumentV1,
    ) -> _FundCalculation:
        fund_node, fund, holding_nodes, disclosure_age_days = self._signal_inputs(nodes)
        holdings = [self._holding_input(node, source) for node, source in holding_nodes]
        expected_count = max(1, int(report_set.max_top_n))
        is_lookthrough = fund is not None and bool(
            fund.is_fund_of_funds or fund.holding_source == "target_etf_lookthrough"
        )
        composite = composite_fund_score(
            fund_payload=fund.public_payload() if fund is not None else {},
            holdings=holdings,
            expected_count=expected_count,
            disclosure_age_days=disclosure_age_days,
            is_lookthrough=is_lookthrough,
            document=document,
        )
        hard_reasons = self._hard_reasons(report_set, fund_node, fund)
        coverage = min(float(report_set.coverage), composite.coverage)
        confidence = min(composite.confidence, coverage)
        fund_state, reasons = decide_signal_state(
            lower=composite.lower,
            coverage=coverage,
            confidence=confidence,
            disclosure_age_days=disclosure_age_days,
            hard_reasons=hard_reasons,
            document=document,
        )
        stock_signals = self._score_holdings(
            report_set, document, holding_nodes, disclosure_age_days, hard_reasons
        )
        holding_factor_summary = summarize_uzi_factor_collection(holdings[: document.report_inputs.top_n])
        return {
            "composite": composite.payload(),
            "holding_factors": holding_factor_summary["stocks"],
            "fund_signal": {
                "state": fund_state.value,
                "score_lower_bound": composite.lower,
                "score_upper_bound": composite.upper,
                "coverage": coverage,
                "confidence": confidence,
                "reasons": reasons,
            },
            "stock_signals": stock_signals,
        }

    @staticmethod
    def _hard_reasons(
        report_set: DailyReportSet, fund_node: DailyReportNode | None, fund: HoldingReportSource | None,
    ) -> list[str]:
        groups = [report_set.data_gaps_json]
        if fund_node is not None:
            groups.append(fund_node.data_gaps_json)
        gaps = {str(value) for group in groups if group for value in group}
        if fund_node is None:
            gaps.add("fund_report_missing")
        if fund is not None:
            if fund.report_allowed is False:
                gaps.add("report_not_allowed")
            critical = _parse_report_count(fund.critical_count)
            if critical is not None and critical > 0:
                gaps.add("critical_issues_present")
        if report_set.status == "blocked":
            gaps.add("daily_report_blocked")
        return sorted(gap for gap in gaps if gap in _HARD_GAPS or gap == "daily_report_blocked")

    @staticmethod
    def _holding_input(node: DailyReportNode, source: HoldingReportSource) -> dict[str, object]:
        return {
            **source.public_payload(),
            "subject_code": node.subject_code,
            "status": node.status,
            "confidence": node.confidence,
            "fund_weight_pct": node.disclosed_weight_pct,
            "effective_weight_pct": node.effective_weight_pct,
            "supported": source.supported,
            "source": source,
        }

    @staticmethod
    def _stock_calculation(
        node: DailyReportNode,
        *,
        source: HoldingReportSource,
        document: StrategyDocumentV1,
        report_set: DailyReportSet,
        disclosure_age_days: int | None,
        parent_hard_reasons: list[str],
    ) -> _ScoredHolding:
        score = extract_uzi_score({"source": source})
        hard: list[str] = []
        if node.status not in {"completed", "available", "final"}:
            hard.append("holding_uzi_incomplete")
        if score is None:
            hard.append("uzi_overall_score_missing")
        if source.report_allowed is False:
            hard.append("report_not_allowed")
        critical = _parse_report_count(source.critical_count)
        if critical is not None and critical > 0:
            hard.append("critical_issues_present")
        lower = score if score is not None else 0.0
        coverage = 1.0 if score is not None and not hard else 0.0
        confidence = min(float(node.confidence or 0.0), 1.0 if score is not None else 0.0)
        state, reasons = decide_signal_state(
            lower=lower,
            coverage=coverage,
            confidence=confidence,
            disclosure_age_days=disclosure_age_days,
            hard_reasons=[*parent_hard_reasons, *hard],
            document=document,
        )
        return {
            "subject_code": node.subject_code,
            "state": state.value,
            "score_lower_bound": lower,
            "score_upper_bound": float(score if score is not None else 100.0),
            "coverage": coverage,
            "confidence": confidence,
            "reasons": reasons,
            "source_node_id": node.id,
            "source_artifact_id": node.artifact_id,
            "report_set_id": report_set.id,
        }

    def _factor_snapshot(
        self, session: Session, *, report_set: DailyReportSet,
        document: StrategyDocumentV1, result: _FundCalculation,
    ) -> FactorSnapshot:
        source_payload = {
            "report_source_hash": report_set.source_hash,
            "report_set_id": report_set.id,
            "report_revision": report_set.revision,
            "extractor_version": document.pins.factor_extractor_version,
            "composite": result["composite"],
        }
        source_hash = hashing.content_hash(source_payload)
        existing = session.scalar(
            select(FactorSnapshot).where(
                FactorSnapshot.subject_type == "fund",
                FactorSnapshot.subject_code == report_set.fund_code,
                FactorSnapshot.as_of_date == report_set.as_of_date,
                FactorSnapshot.extractor_version == document.pins.factor_extractor_version,
                FactorSnapshot.source_hash == source_hash,
            )
        )
        if existing is not None:
            return existing
        scores = result["composite"]
        composite: dict[str, object] = dict(scores)
        if result["holding_factors"]:
            composite["holding_factors"] = [
                {
                    "symbol": item["symbol"],
                    "name": item["name"],
                    "weight_pct": item["weight_pct"],
                    "factor_values": item["factor_values"],
                }
                for item in result["holding_factors"]
            ]
        missing = sorted(
            {
                factor
                for module in scores["modules"].values()
                for factor in module["missing"]
            }
        )
        row = FactorSnapshot(
            report_set_id=report_set.id,
            subject_type="fund",
            subject_code=report_set.fund_code,
            as_of_date=report_set.as_of_date,
            extractor_version=document.pins.factor_extractor_version,
            factors_json=composite,
            missing_factors_json=missing,
            score_lower_bound=scores["score_lower_bound"],
            score_upper_bound=scores["score_upper_bound"],
            confidence=scores["confidence"],
            source_hash=source_hash,
        )
        session.add(row)
        session.flush()
        return row

    @staticmethod
    def _activate_pending(assignment: StrategyAssignment, effective_date: date) -> None:
        if assignment.pending_version_id and assignment.effective_from <= effective_date:
            assignment.active_version_id = assignment.pending_version_id
            assignment.pending_version_id = None

    @staticmethod
    def _version_for_assignment(
        session: Session,
        assignment: StrategyAssignment,
        version_id: str | None,
    ) -> StrategyVersion:
        version = session.get(StrategyVersion, version_id)
        if version is None:
            raise StrategyDomainError(
                "strategy_version_not_found",
                "Assignment 的策略版本不存在",
                status_code=409,
            )
        if version.strategy_id != assignment.strategy_id:
            raise StrategyConflict(
                "assignment_strategy_version_mismatch",
                "所选策略版本不属于当前 Assignment 的策略",
            )
        return version

    @staticmethod
    def _signal_payload(row: TradeSignal) -> dict[str, object]:
        plan = ExecutionPlan.parse_optional(row.execution_plan_json)
        return {
            "id": row.id,
            "kind": row.kind,
            "subject_code": row.subject_code,
            "strategy_version_id": row.strategy_version_id,
            "assignment_id": row.assignment_id,
            "as_of_date": row.as_of_date,
            "revision": row.revision,
            "state": row.state,
            "execution_plan": plan.public_payload() if plan is not None else None,
            "score_lower_bound": row.score_lower_bound,
            "score_upper_bound": row.score_upper_bound,
            "confidence": row.confidence,
            "coverage": row.coverage,
            "reasons": row.reasons_json,
            "factor_snapshot_id": row.factor_snapshot_id,
            "source_report_set_id": row.source_report_set_id,
            "effective_from": row.effective_from,
            "expires_after": row.expires_after,
            "carried_from_signal_id": row.carried_from_signal_id,
            "content_hash": row.content_hash,
            "created_at": row.created_at,
        }

    def extract_uzi_factors_from_report_set(
        self,
        scope: OwnerScope,
        report_set_id: str,
        *,
        symbol: str | None = None,
    ) -> dict[str, object]:
        with self.database.session() as session:
            report_set = self.repository.get_report_set(
                session,
                report_set_id,
                tenant_id=scope.tenant_id,
                user_id=scope.user_id,
            )
            if report_set is None:
                raise StrategyDomainError("daily_report_set_not_found", "未找到日报版本", status_code=404)
            nodes = self.repository.list_report_nodes(session, report_set.id)
            holding_nodes = [
                self._holding_input(node, HoldingReportSource.from_db(node.source_json))
                for node in nodes
                if node.node_type == "holding_uzi"
            ]
        if symbol:
            target = symbol.strip().upper()
            holding_nodes = [
                row for row in holding_nodes
                if str(row["subject_code"]).upper() in {target, target.split(".")[0]}
                or str(row["subject_code"]).upper().startswith(f"{target.split('.')[0]}.")
            ]
        summary = summarize_uzi_factor_collection(holding_nodes)
        return {
            "source": {
                "kind": "daily_report_set",
                "report_set_id": report_set.id,
                "fund_code": report_set.fund_code,
                "fund_name": report_set.fund_name,
                "as_of_date": report_set.as_of_date.isoformat(),
            },
            "portfolio_factors": summary["portfolio_factors"],
            "stocks": summary["stocks"],
        }

    @staticmethod
    def _factor_payload(row: FactorSnapshot) -> dict[str, object]:
        return {
            "id": row.id,
            "report_set_id": row.report_set_id,
            "subject_type": row.subject_type,
            "subject_code": row.subject_code,
            "as_of_date": row.as_of_date,
            "extractor_version": row.extractor_version,
            "factors": row.factors_json,
            "missing_factors": row.missing_factors_json,
            "score_lower_bound": row.score_lower_bound,
            "score_upper_bound": row.score_upper_bound,
            "confidence": row.confidence,
            "source_hash": row.source_hash,
        }


def decide_signal_state(
    *,
    lower: float,
    coverage: float,
    confidence: float,
    disclosure_age_days: int | None,
    hard_reasons: list[str],
    document: StrategyDocumentV1,
) -> tuple[SignalState, list[str]]:
    reasons = list(dict.fromkeys(str(reason) for reason in hard_reasons if str(reason)))
    gates = document.quality_gates
    thresholds = document.signal_thresholds
    if reasons:
        return SignalState.BLOCKED, reasons
    if disclosure_age_days is None:
        return SignalState.BLOCKED, ["holding_disclosure_age_unverified"]
    if disclosure_age_days > gates.max_holding_staleness_days:
        return SignalState.BLOCKED, [
            f"holding_disclosure_stale:{disclosure_age_days}>{gates.max_holding_staleness_days}"
        ]
    if coverage < gates.minimum_coverage:
        return SignalState.BLOCKED, [
            f"coverage_below_minimum:{coverage:.4f}<{gates.minimum_coverage:.4f}"
        ]
    if confidence < thresholds.minimum_confidence:
        return SignalState.BLOCKED, [
            f"confidence_below_minimum:{confidence:.4f}<{thresholds.minimum_confidence:.4f}"
        ]
    if lower >= thresholds.buy:
        state = SignalState.ALLOW_BUY
        reasons.append(f"score_at_or_above_buy:{lower:.4f}>={thresholds.buy:.4f}")
    elif lower >= thresholds.watch:
        state = SignalState.WATCH
        reasons.append(f"score_in_watch_range:{lower:.4f}")
    else:
        state = SignalState.AVOID
        reasons.append(f"score_below_watch:{lower:.4f}<{thresholds.watch:.4f}")
    if coverage < gates.normal_coverage and state == SignalState.ALLOW_BUY:
        state = SignalState.WATCH
        reasons.append(f"coverage_caps_state_to_watch:{coverage:.4f}<{gates.normal_coverage:.4f}")
    return state, reasons


def _parse_report_count(value: float | str | None) -> int | None:
    number = parse_python_float(value)
    return None if number is None or math.isnan(number) else int(number)


__all__ = ["SignalEngineService", "decide_signal_state"]
