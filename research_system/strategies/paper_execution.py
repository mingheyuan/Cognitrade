from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from datetime import date, datetime
from typing import Literal, NotRequired, Protocol, TypedDict, Unpack, cast
from zoneinfo import ZoneInfo

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from research_system.contracts.report_sources import HoldingReportSource
from research_system.strategies.backtesting.instruments import (
    AssetType,
    InstrumentResolver,
)
from research_system.strategies.contracts import (
    BacktestMode,
    GovernanceState,
    SignalState,
    StrategyDocumentV1,
    StrategyLifecycle,
    is_report_conditions,
    parse_strategy_document,
)
from research_system.strategies.database import StrategyDatabase
from research_system.strategies.errors import StrategyConflict, StrategyDomainError
from research_system.strategies.models import (
    DailyReportNode,
    DailyReportSet,
    PaperStrategyBinding,
    Strategy,
    StrategyAssignment,
    StrategyPaperOrder,
    StrategyVerification,
    StrategyVersion,
    TradeSignal,
)
from research_system.strategies.repository import StrategyRepository
from research_system.strategies.service import OwnerScope
from research_system.strategies.trading_calendar import is_trading_day


@dataclass(frozen=True)
class _OrderContext:
    binding: PaperStrategyBinding
    version: StrategyVersion
    strategy: Strategy
    assignment: StrategyAssignment
    signal: TradeSignal
    document: StrategyDocumentV1


class _Authorization(TypedDict):
    binding: PaperStrategyBinding
    version: StrategyVersion
    signal: TradeSignal
    asset_type: Literal["stock", "otc_fund", "exchange_fund"]
    order_type: str | None
    target_weight: float
    execution_profile: dict[str, object]


class _OrderSnapshot(TypedDict):
    binding_id: str
    signal_id: str
    side: str
    quantity: int
    technical_reason: str
    trading_date: str
    order_type: str
    limit_price: float | None


@dataclass(frozen=True)
class _OrderRequest:
    client_order_id: str
    day: date
    snapshot: _OrderSnapshot


class _OrderParameters(TypedDict):
    tenant_id: str
    user_id: str
    symbol: str
    side: str
    quantity: int
    client_order_id: str
    order_type: str
    limit_price: float | None
    execution_profile: dict[str, object]
    asset_type: str
    amount: NotRequired[float]
    shares: NotRequired[float]


class _Quotes(Protocol):
    def get_live_quote(self, symbol: str, /, *, refresh: bool) -> Mapping[str, object]: ...


class _PaperTrading(Protocol):
    @property
    def market_data(self) -> _Quotes: ...
    def get_account(self, *, tenant_id: str, user_id: str) -> Mapping[str, object]: ...
    def get_portfolio(self, *, tenant_id: str, user_id: str) -> Mapping[str, object]: ...
    def place_order(self, **params: Unpack[_OrderParameters]) -> Mapping[str, object]: ...


class _Portfolio(TypedDict, total=False):
    summary: dict[str, str | float | None]
    positions: list[dict[str, str | float | None]] | None


class StrategyPaperExecutionService:
    """Authorize strategy-originated paper orders against an exact Promoted binding."""

    def __init__(self, database: StrategyDatabase, *, paper_trading: _PaperTrading) -> None:
        self.database = database
        self.paper_trading = paper_trading
        self.repository = StrategyRepository()

    def submit(
        self,
        scope: OwnerScope,
        *,
        binding_id: str,
        signal_id: str,
        side: str,
        quantity: int,
        technical_reason: str,
        client_order_id: str,
        trading_date: date | None = None,
        order_type: str = "market",
        limit_price: float | None = None,
    ) -> dict[str, object]:
        request = _parse_order(
            binding_id,
            signal_id,
            side,
            quantity,
            technical_reason,
            client_order_id,
            trading_date,
            order_type,
            limit_price,
        )
        with self.database.session() as session:
            existing = _existing_order(session, scope, request.client_order_id)
            if existing is not None:
                return self._parse_payload(existing, request.snapshot)
            context = self._authorize(
                session,
                scope,
                binding_id=binding_id,
                signal_id=signal_id,
                side=request.snapshot["side"],
                technical_reason=request.snapshot["technical_reason"],
                trading_date=request.day,
            )
        # The account service receives the original order type and limit. Only
        # the idempotency comparison uses their normalized representation.
        paper_order = self._place_order(scope, request, context, order_type, limit_price)
        return self._save_order(scope, request, context, paper_order)

    def _place_order(
        self,
        scope: OwnerScope,
        request: _OrderRequest,
        context: _Authorization,
        order_type: str,
        limit_price: float | None,
    ) -> Mapping[str, object]:
        account = self.paper_trading.get_account(
            tenant_id=scope.tenant_id,
            user_id=scope.user_id,
        )
        if context["binding"].account_id not in {"paper-default", str(account["account_id"])}:
            raise StrategyConflict(
                "paper_account_binding_mismatch",
                "Promoted 绑定与当前模拟账户不一致",
                details={
                    "binding_account_id": context["binding"].account_id,
                    "active_account_id": account["account_id"],
                },
            )
        normalized_side = request.snapshot["side"]
        normalized_quantity = request.snapshot["quantity"]
        if normalized_side == "buy":
            self._enforce_position_cap(
                scope,
                symbol=context["signal"].subject_code,
                quantity=normalized_quantity,
                target_weight=context["target_weight"],
                asset_type=context["asset_type"],
            )
        place_kwargs: _OrderParameters = {
            "tenant_id": scope.tenant_id,
            "user_id": scope.user_id,
            "symbol": context["signal"].subject_code,
            "side": normalized_side,
            "quantity": normalized_quantity,
            "client_order_id": request.client_order_id,
            "order_type": context["order_type"] or order_type,
            "limit_price": limit_price,
            "execution_profile": context["execution_profile"],
            "asset_type": context["asset_type"],
        }
        if context["asset_type"] == "otc_fund":
            if normalized_side == "buy":
                place_kwargs["amount"] = float(normalized_quantity)
            else:
                place_kwargs["shares"] = float(normalized_quantity)
        return self.paper_trading.place_order(**place_kwargs)

    def _save_order(
        self,
        scope: OwnerScope,
        request: _OrderRequest,
        context: _Authorization,
        paper_order: Mapping[str, object],
    ) -> dict[str, object]:
        try:
            with self.database.session() as session:
                replay = _existing_order(session, scope, request.client_order_id)
                if replay is not None:
                    return self._parse_payload(replay, request.snapshot)
                row = _parse_paper_order(scope, request, context, paper_order)
                session.add(row)
                session.flush()
                self.repository.append_event(
                    session,
                    strategy_id=context["version"].strategy_id,
                    tenant_id=scope.tenant_id,
                    user_id=scope.user_id,
                    actor_id=scope.actor_id,
                    event_type="paper_order_submitted",
                    payload={
                        "strategy_paper_order_id": row.id,
                        "paper_order_id": row.paper_order_id,
                        "binding_id": row.binding_id,
                        "strategy_version_id": row.strategy_version_id,
                        "signal_id": row.signal_id,
                        "source_report_set_id": row.source_report_set_id,
                        "side": row.side,
                        "quantity": row.quantity,
                        "technical_reason": row.technical_reason,
                    },
                )
                return self._parse_payload(row, None)
        except IntegrityError:
            with self.database.session() as session:
                replay = _existing_order(session, scope, request.client_order_id)
                if replay is None:
                    raise
                return self._parse_payload(replay, request.snapshot)

    def list(self, scope: OwnerScope, *, binding_id: str | None = None) -> dict[str, object]:
        with self.database.session() as session:
            query = select(StrategyPaperOrder).where(
                StrategyPaperOrder.tenant_id == scope.tenant_id,
                StrategyPaperOrder.user_id == scope.user_id,
            )
            if binding_id:
                query = query.where(StrategyPaperOrder.binding_id == binding_id)
            rows = list(session.scalars(query.order_by(StrategyPaperOrder.created_at.desc())))
            return {"orders": [self._parse_payload(row, None) for row in rows]}

    def _authorize(
        self,
        session: Session,
        scope: OwnerScope,
        *,
        binding_id: str,
        signal_id: str,
        side: str,
        technical_reason: str,
        trading_date: date,
    ) -> _Authorization:
        binding, version, strategy = _require_promotion(session, scope, binding_id)
        signal, assignment = _require_latest_signal(
            session, scope, binding, version, signal_id, trading_date
        )
        context = _OrderContext(
            binding, version, strategy, assignment, signal, _paper_document(version)
        )
        self._authorize_side(session, context, side, technical_reason, trading_date)
        if binding.mode == BacktestMode.FUND_ONLY.value:
            return _fund_authorization(session, context, side)
        return _stock_authorization(session, context)

    def _authorize_side(
        self,
        session: Session,
        context: _OrderContext,
        side: str,
        technical_reason: str,
        trading_date: date,
    ) -> None:
        if side == "buy":
            if (
                context.strategy.lifecycle == StrategyLifecycle.ARCHIVED.value
                or context.assignment.paused
                or not context.assignment.enabled
            ):
                raise StrategyConflict(
                    "paper_strategy_paused", "归档、暂停或禁用的策略绑定不能新增买入"
                )
            if not _is_technical_entry(technical_reason, document=context.document):
                raise StrategyConflict(
                    "paper_buy_reason_invalid",
                    "买入必须由已登记的技术入场或再平衡事件触发",
                )
            if context.signal.state != SignalState.ALLOW_BUY.value:
                raise StrategyConflict("paper_buy_not_allowed", "个股信号未授予新增买入许可")
            if context.binding.mode != BacktestMode.SINGLE_STOCK.value:
                fund_gate = self._latest_fund_gate(
                    session,
                    assignment_id=context.assignment.id,
                    strategy_version_id=context.version.id,
                    trading_date=trading_date,
                )
                if fund_gate is None or fund_gate.state != SignalState.ALLOW_BUY.value:
                    raise StrategyConflict("paper_fund_gate_not_allowed", "基金总门禁未授予新增买入许可")
        elif not _is_technical_exit(technical_reason, document=context.document):
            raise StrategyConflict(
                "paper_sell_reason_invalid", "卖出必须由已登记的技术、风险或报告退出事件触发"
            )
        elif (
            context.signal.state != SignalState.AVOID.value and technical_reason == "report_gate_avoid"
        ):
            raise StrategyConflict("paper_sell_reason_invalid", "非 AVOID 信号不能使用报告门禁退出原因")

    @staticmethod
    def _latest_fund_gate(
        session: Session,
        *,
        assignment_id: str,
        strategy_version_id: str,
        trading_date: date,
    ) -> TradeSignal | None:
        row = session.scalar(
            select(TradeSignal)
            .where(
                TradeSignal.assignment_id == assignment_id,
                TradeSignal.strategy_version_id == strategy_version_id,
                TradeSignal.kind == "fund",
                TradeSignal.effective_from <= trading_date,
            )
            .order_by(TradeSignal.effective_from.desc(), TradeSignal.revision.desc())
        )
        if row is not None and row.expires_after is not None and row.expires_after < trading_date:
            return None
        if row is not None:
            report = session.get(DailyReportSet, row.source_report_set_id)
            if (
                report is None
                or report.status not in {"final", "final_partial"}
                or report.as_of_date >= trading_date
                or report.effective_date > trading_date
            ):
                return None
        return row

    def _enforce_position_cap(
        self, scope: OwnerScope, *, symbol: str, quantity: int, target_weight: float, asset_type: str
    ) -> None:
        portfolio = self.paper_trading.get_portfolio(tenant_id=scope.tenant_id, user_id=scope.user_id)
        equity, current_value = _parse_position(cast(_Portfolio, portfolio), symbol)
        if asset_type == "otc_fund":
            requested_value = float(quantity)
            message = "策略模拟申购将超过单基金仓位上限"
        else:
            # Only an explicit exchange order can request a live execution quote.
            quote = self.paper_trading.market_data.get_live_quote(symbol, refresh=True)
            requested_value = quantity * float(cast(float | str, quote["latest_price"]))
            message = "策略模拟买入将超过披露权重或单票仓位上限"
        maximum_value = equity * target_weight
        if current_value + requested_value > maximum_value + 0.01:
            raise StrategyConflict(
                "paper_target_weight_exceeded",
                message,
                details={
                    "target_weight": target_weight,
                    "maximum_value": round(maximum_value, 2),
                    "current_value": round(current_value, 2),
                    "requested_value": round(requested_value, 2),
                },
            )

    @staticmethod
    def _assert_idempotent_request(
        row: StrategyPaperOrder,
        request_snapshot: Mapping[str, object],
        stored: object,
    ) -> None:
        if stored is None:
            stored = {
                "binding_id": row.binding_id,
                "signal_id": row.signal_id,
                "side": row.side,
                "quantity": row.quantity,
                "technical_reason": row.technical_reason,
            }
            comparable: Mapping[str, object] = {key: request_snapshot[key] for key in stored}
        else:
            comparable = request_snapshot
        if stored != comparable:
            raise StrategyConflict(
                "idempotency_key_reused",
                "同一 client_order_id 不能用于不同的策略模拟委托",
            )

    @classmethod
    def _parse_payload(
        cls, row: StrategyPaperOrder, request_snapshot: _OrderSnapshot | None
    ) -> dict[str, object]:
        stored_payload = dict(row.order_payload_json or {})
        if request_snapshot is not None:
            cls._assert_idempotent_request(
                row, request_snapshot, stored_payload.get("strategy_request")
            )
        paper_order = stored_payload.get("paper_order", stored_payload)
        return {
            "id": row.id,
            "binding_id": row.binding_id,
            "strategy_version_id": row.strategy_version_id,
            "signal_id": row.signal_id,
            "source_report_set_id": row.source_report_set_id,
            "client_order_id": row.client_order_id,
            "paper_order_id": row.paper_order_id,
            "symbol": row.symbol,
            "side": row.side,
            "quantity": row.quantity,
            "technical_reason": row.technical_reason,
            "status": row.status,
            "paper_order": paper_order,
            "created_at": row.created_at,
            "idempotent_replay": request_snapshot is not None,
        }


def _parse_order(
    binding_id: str,
    signal_id: str,
    side: str,
    quantity: int,
    technical_reason: str,
    client_order_id: str,
    trading_date: date | None,
    order_type: str,
    limit_price: float | None,
) -> _OrderRequest:
    day = trading_date or datetime.now(ZoneInfo("Asia/Shanghai")).date()
    normalized_side = str(side or "").strip().lower()
    normalized_reason = str(technical_reason or "").strip()
    normalized_client_order_id = str(client_order_id or "").strip()
    if normalized_side not in {"buy", "sell"}:
        raise StrategyDomainError("invalid_order_side", "策略模拟委托方向只能是 buy 或 sell")
    try:
        normalized_quantity = int(quantity)
    except (TypeError, ValueError) as exc:
        raise StrategyDomainError("invalid_quantity", "策略模拟委托数量必须是正整数") from exc
    if isinstance(quantity, bool) or normalized_quantity <= 0:
        raise StrategyDomainError("invalid_quantity", "策略模拟委托数量必须是正整数")
    if not normalized_reason or len(normalized_reason) > 128:
        raise StrategyDomainError("technical_reason_required", "策略模拟委托必须提供可审计技术原因")
    if not normalized_client_order_id or len(normalized_client_order_id) > 128:
        raise StrategyDomainError(
            "invalid_client_order_id", "client_order_id 不能为空且不能超过 128 字符"
        )
    if not is_trading_day(day):
        raise StrategyConflict("paper_order_non_trading_day", "策略模拟委托日期必须是交易日")
    request_snapshot: _OrderSnapshot = {
        "binding_id": binding_id,
        "signal_id": signal_id,
        "side": normalized_side,
        "quantity": normalized_quantity,
        "technical_reason": normalized_reason,
        "trading_date": day.isoformat(),
        "order_type": str(order_type or "").strip().lower(),
        "limit_price": None if limit_price is None else float(limit_price),
    }

    return _OrderRequest(normalized_client_order_id, day, request_snapshot)


def _existing_order(
    session: Session, scope: OwnerScope, client_order_id: str
) -> StrategyPaperOrder | None:
    return session.scalar(
        select(StrategyPaperOrder).where(
            StrategyPaperOrder.tenant_id == scope.tenant_id,
            StrategyPaperOrder.user_id == scope.user_id,
            StrategyPaperOrder.client_order_id == client_order_id,
        )
    )


def _parse_position(portfolio: _Portfolio, symbol: str) -> tuple[float, float]:
    equity = float(portfolio.get("summary", {}).get("equity") or 0.0)
    if equity <= 0:
        raise StrategyConflict("paper_account_equity_unavailable", "模拟账户净值不可用")
    position = next(
        (row for row in portfolio.get("positions") or [] if str(row.get("symbol")) == symbol), None
    )
    current_value = float(position.get("market_value") or 0.0) if position else 0.0
    return equity, current_value


def _parse_paper_order(
    scope: OwnerScope,
    request: _OrderRequest,
    context: _Authorization,
    paper_order: Mapping[str, object],
) -> StrategyPaperOrder:
    return StrategyPaperOrder(
        tenant_id=scope.tenant_id,
        user_id=scope.user_id,
        binding_id=context["binding"].id,
        strategy_version_id=context["version"].id,
        signal_id=context["signal"].id,
        source_report_set_id=context["signal"].source_report_set_id,
        client_order_id=request.client_order_id,
        paper_order_id=str(paper_order.get("order_id") or "") or None,
        symbol=context["signal"].subject_code,
        side=request.snapshot["side"],
        quantity=request.snapshot["quantity"],
        technical_reason=request.snapshot["technical_reason"],
        status=str(paper_order.get("status") or "submitted"),
        order_payload_json={
            "strategy_request": request.snapshot,
            "paper_order": dict(paper_order),
        },
    )


def _require_promotion(
    session: Session, scope: OwnerScope, binding_id: str
) -> tuple[PaperStrategyBinding, StrategyVersion, Strategy]:
    binding = session.scalar(
        select(PaperStrategyBinding).where(
            PaperStrategyBinding.id == binding_id,
            PaperStrategyBinding.tenant_id == scope.tenant_id,
            PaperStrategyBinding.user_id == scope.user_id,
        )
    )
    if binding is None:
        raise StrategyDomainError(
            "paper_strategy_binding_not_found", "Promoted 模拟盘绑定不存在", status_code=404
        )
    version = session.get(StrategyVersion, binding.strategy_version_id)
    if version is None or version.governance_state != GovernanceState.PROMOTED.value:
        raise StrategyConflict(
            "strategy_version_not_promoted",
            "只有当前绑定的 Promoted 版本可以提交策略模拟委托",
        )
    strategy = session.get(Strategy, version.strategy_id)
    if strategy is None or strategy.tenant_id != scope.tenant_id or strategy.user_id != scope.user_id:
        raise StrategyDomainError("strategy_version_not_found", "策略版本不存在", status_code=404)
    confirmed = session.scalar(
        select(StrategyVerification.id).where(
            StrategyVerification.tenant_id == scope.tenant_id,
            StrategyVerification.user_id == scope.user_id,
            StrategyVerification.strategy_version_id == version.id,
            StrategyVerification.status == GovernanceState.VERIFIED.value,
            StrategyVerification.machine_passed.is_(True),
            StrategyVerification.confirmed_at.is_not(None),
        )
    )
    if confirmed is None:
        raise StrategyConflict("strategy_version_not_verified", "Promoted 版本缺少有效人工确认记录")
    if binding.mode not in {
        BacktestMode.HOLDINGS_PORTFOLIO.value,
        BacktestMode.SINGLE_STOCK.value,
        BacktestMode.FUND_ONLY.value,
    }:
        raise StrategyConflict(
            "paper_mode_not_supported",
            "当前模拟盘执行适配器不支持该回测模式",
        )
    return binding, version, strategy


def _require_latest_signal(
    session: Session,
    scope: OwnerScope,
    binding: PaperStrategyBinding,
    version: StrategyVersion,
    signal_id: str,
    trading_date: date,
) -> tuple[TradeSignal, StrategyAssignment]:
    signal = session.scalar(
        select(TradeSignal).where(
            TradeSignal.id == signal_id,
            TradeSignal.tenant_id == scope.tenant_id,
            TradeSignal.user_id == scope.user_id,
            TradeSignal.strategy_version_id == version.id,
        )
    )
    if signal is None:
        raise StrategyDomainError("trade_signal_not_found", "交易信号不存在", status_code=404)
    assignment = session.scalar(
        select(StrategyAssignment).where(
            StrategyAssignment.id == signal.assignment_id,
            StrategyAssignment.tenant_id == scope.tenant_id,
            StrategyAssignment.user_id == scope.user_id,
            StrategyAssignment.strategy_id == version.strategy_id,
            StrategyAssignment.fund_code == binding.fund_code,
            StrategyAssignment.mode == binding.mode,
        )
    )
    expected_kind = "fund" if binding.mode == BacktestMode.FUND_ONLY.value else "holding_stock"
    if assignment is None or signal.kind != expected_kind or (
        binding.mode == BacktestMode.SINGLE_STOCK.value
        and signal.subject_code != binding.fund_code.split(".")[0]
    ):
        raise StrategyConflict("paper_signal_binding_mismatch", "信号不属于当前 Promoted 策略绑定")
    latest_signal = session.scalar(
        select(TradeSignal)
        .where(
            TradeSignal.assignment_id == assignment.id,
            TradeSignal.strategy_version_id == version.id,
            TradeSignal.kind == signal.kind,
            TradeSignal.subject_code == signal.subject_code,
            TradeSignal.effective_from <= trading_date,
        )
        .order_by(
            TradeSignal.effective_from.desc(),
            TradeSignal.as_of_date.desc(),
            TradeSignal.revision.desc(),
            TradeSignal.created_at.desc(),
        )
    )
    if latest_signal is None or latest_signal.id != signal.id:
        raise StrategyConflict("paper_signal_superseded", "只能使用交易日当时最新生效的个股信号")
    if signal.effective_from > trading_date or (
        signal.expires_after is not None and signal.expires_after < trading_date
    ):
        raise StrategyConflict("paper_signal_not_effective", "信号在委托交易日尚未生效或已经过期")
    report = session.get(DailyReportSet, signal.source_report_set_id)
    if (
        report is None
        or report.as_of_date >= trading_date
        or report.effective_date > trading_date
        or report.status not in {"final", "final_partial"}
    ):
        raise StrategyConflict(
            "paper_signal_point_in_time_invalid", "信号来源日报不满足 point-in-time 交易边界"
        )
    return signal, assignment


def _paper_document(version: StrategyVersion) -> StrategyDocumentV1:
    document = parse_strategy_document(version.document_json)
    if is_report_conditions(document):
        raise StrategyConflict(
            "report_condition_paper_execution_unsupported",
            "原生报告条件当前仅支持冻结回测；模拟委托不能使用旧均线和基金门禁执行该版本",
        )
    return cast(StrategyDocumentV1, document)


def _fund_authorization(session: Session, context: _OrderContext, side: str) -> _Authorization:
    fund_node = session.scalar(
        select(DailyReportNode).where(
            DailyReportNode.report_set_id == context.signal.source_report_set_id,
            DailyReportNode.node_type == "fund_report",
        )
    )
    fund_payload = (
        HoldingReportSource.from_db(fund_node.source_json).public_payload()
        if fund_node is not None
        else {}
    )
    instrument = InstrumentResolver.resolve_fund(
        fund_payload,
        code=context.binding.fund_code,
        name=context.assignment.fund_name or context.binding.fund_code,
    )
    if instrument.asset_type == AssetType.EXCHANGE_FUND:
        rules = context.document.asset_execution.exchange_fund
        return {
            "binding": context.binding,
            "version": context.version,
            "signal": context.signal,
            "asset_type": "exchange_fund",
            "order_type": None,
            "target_weight": 1.0,
            "execution_profile": {
                "model_id": f"strategy-etf:{context.version.id}",
                "asset_type": "exchange_fund",
                "board_lot": rules.board_lot,
                "commission_rate": rules.commission_rate,
                "minimum_commission": rules.minimum_commission,
                "transfer_fee_rate": 0.0,
                "stamp_duty_rate": 0.0,
                "settlement": rules.settlement,
            },
        }
    otc_rules = context.document.asset_execution.otc_fund
    return {
        "binding": context.binding,
        "version": context.version,
        "signal": context.signal,
        "asset_type": "otc_fund",
        "order_type": "nav_subscribe" if side == "buy" else "nav_redeem",
        "target_weight": float(otc_rules.max_position_pct) / 100.0,
        "execution_profile": {
            "model_id": f"strategy-otc:{context.version.id}",
            "asset_type": "otc_fund",
            "board_lot": 1,
            "commission_rate": otc_rules.subscription_fee_rate_fallback,
            "redemption_fee_rate": otc_rules.redemption_fee_rate_fallback,
            "minimum_commission": 0.0,
            "transfer_fee_rate": 0.0,
            "stamp_duty_rate": 0.0,
            "subscription_confirmation_days": otc_rules.subscription_confirmation_days,
            "redemption_confirmation_days": otc_rules.redemption_confirmation_days,
            "settlement": "NAV",
        },
    }


def _stock_authorization(session: Session, context: _OrderContext) -> _Authorization:
    node = session.scalar(
        select(DailyReportNode).where(
            DailyReportNode.report_set_id == context.signal.source_report_set_id,
            DailyReportNode.node_type == "holding_uzi",
            DailyReportNode.subject_code == context.signal.subject_code,
        )
    )
    if node is None:
        raise StrategyConflict("paper_holding_weight_missing", "信号来源日报缺少对应持仓权重")
    disclosed = max(0.0, float(node.effective_weight_pct or node.disclosed_weight_pct or 0.0)) / 100.0
    target_weight = min(disclosed, context.document.execution.max_single_stock_pct / 100.0)
    if target_weight <= 0:
        raise StrategyConflict("paper_holding_weight_missing", "对应持仓没有可执行目标权重")
    rules = context.document.asset_execution.stock
    return {
        "binding": context.binding,
        "version": context.version,
        "signal": context.signal,
        "asset_type": "stock",
        "order_type": None,
        "target_weight": target_weight,
        "execution_profile": {
            "model_id": f"strategy-stock:{context.version.id}",
            "asset_type": "stock",
            "board_lot": rules.board_lot,
            "commission_rate": rules.commission_rate,
            "minimum_commission": rules.minimum_commission,
            "transfer_fee_rate": rules.transfer_fee_rate,
            "stamp_duty_rate": rules.stamp_duty_rate,
            "settlement": rules.settlement,
        },
    }


def _is_technical_entry(reason: str, *, document: StrategyDocumentV1) -> bool:
    normalized = reason.strip().lower()
    expected = f"ma{document.execution.fast_period}_cross_above_ma{document.execution.slow_period}"
    return (
        normalized == expected
        or normalized in {
            "scheduled_rebalance",
            "report_rebalance",
            "target_weight_rebalance",
        }
    )


def _is_technical_exit(reason: str, *, document: StrategyDocumentV1) -> bool:
    normalized = reason.strip().lower()
    expected = f"ma{document.execution.fast_period}_cross_below_ma{document.execution.slow_period}"
    return (
        normalized == expected
        or normalized in {
            "risk_exit",
            "forced_risk_exit",
            "target_weight_rebalance",
            "report_gate_avoid",
        }
    )


__all__ = ["StrategyPaperExecutionService"]
