from collections.abc import Mapping
from datetime import date, timedelta
from unittest.mock import Mock

import pytest
from sqlalchemy.orm import Session

from research_system.strategies.contracts import StrategyDocumentV1, StrategyDocumentV2
from research_system.strategies.errors import StrategyConflict
from research_system.strategies.models import (
    DailyReportNode,
    DailyReportSet,
    PaperStrategyBinding,
    Strategy,
    StrategyAssignment,
    StrategyVersion,
    TradeSignal,
)
from research_system.strategies.paper_execution import StrategyPaperExecutionService
from research_system.strategies.service import OwnerScope

DAY = date(2026, 8, 4)


class _Records:
    def __init__(self, code: str, category: str) -> None:
        self.owner = OwnerScope("t", "u", "actor")
        self.binding = PaperStrategyBinding(
            id="b", mode="fund_only", strategy_version_id="v", fund_code=code
        )
        self.version = StrategyVersion(
            id="v",
            strategy_id="p",
            governance_state="promoted",
            document_json=StrategyDocumentV1().model_dump(mode="json"),
        )
        self.strategy = Strategy(
            id="p", tenant_id="t", user_id="u", lifecycle="published"
        )
        self.assignment = StrategyAssignment(
            id="a", fund_name="sample", paused=False, enabled=True
        )
        self.signal = TradeSignal(
            id="s",
            kind="fund",
            state="ALLOW_BUY",
            assignment_id="a",
            subject_code=code,
            source_report_set_id="r",
            effective_from=DAY,
            expires_after=DAY,
        )
        self.report = DailyReportSet(
            status="final_partial",
            as_of_date=DAY - timedelta(days=1),
            effective_date=DAY,
        )
        self.node = DailyReportNode(source_json={"fund_type": category})
        self.paper = Mock()
        self.service = StrategyPaperExecutionService(Mock(), paper_trading=self.paper)

    def use_report_conditions(self) -> None:
        self.binding.mode = "holdings_portfolio"
        self.signal.kind = "holding_stock"
        self.signal.subject_code = "600001"
        self.version.document_json = StrategyDocumentV2().model_dump(mode="json")

    def authorize(self, side: str) -> Mapping[str, object]:
        session = Mock(spec=Session)
        rows = [self.binding, "verified", self.signal, self.assignment, self.signal]
        reports = [self.version, self.strategy, self.report]
        if side == "buy":
            rows.append(self.signal)
            reports.append(self.report)
        rows.append(self.node)
        session.scalar.side_effect = rows
        session.get.side_effect = reports
        return self.service._authorize(
            session,
            self.owner,
            binding_id="b",
            signal_id="s",
            side=side,
            technical_reason="target_weight_rebalance",
            trading_date=DAY,
        )


def test_exchange_fund_on_last_effective_day_preserves_identity_and_profile() -> None:
    data = _Records("510300", "ETF")
    context = data.authorize("buy")
    assert context["binding"] is data.binding
    assert context["signal"] is data.signal
    assert context["version"] is data.version
    assert context["order_type"] is None
    assert context["asset_type"] == "exchange_fund"
    assert context["target_weight"] == 1.0
    rules = StrategyDocumentV1().asset_execution.exchange_fund
    assert context["execution_profile"] == {
        "model_id": "strategy-etf:v",
        "asset_type": "exchange_fund",
        "board_lot": rules.board_lot,
        "commission_rate": rules.commission_rate,
        "minimum_commission": rules.minimum_commission,
        "transfer_fee_rate": 0.0,
        "stamp_duty_rate": 0.0,
        "settlement": rules.settlement,
    }
    assert data.paper.mock_calls == []


@pytest.mark.parametrize(
    ("side", "order_type"), [("buy", "nav_subscribe"), ("sell", "nav_redeem")]
)
def test_otc_fund_uses_the_corresponding_confirmation_rules(
    side: str, order_type: str
) -> None:
    data = _Records("001234", "混合型")
    context = data.authorize(side)
    rules = StrategyDocumentV1().asset_execution.otc_fund
    assert context["asset_type"] == "otc_fund"
    assert context["order_type"] == order_type
    assert context["target_weight"] == rules.max_position_pct / 100
    profile = context["execution_profile"]
    assert isinstance(profile, dict)
    assert profile["settlement"] == "NAV"
    assert (
        profile["subscription_confirmation_days"]
        == rules.subscription_confirmation_days
    )
    assert profile["redemption_confirmation_days"] == rules.redemption_confirmation_days
    assert data.paper.mock_calls == []


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("as_of_date", DAY),
        ("effective_date", DAY + timedelta(days=1)),
        ("status", "draft"),
    ],
)
def test_unavailable_report_is_rejected_before_execution_rules(
    field: str, value: str | date
) -> None:
    data = _Records("510300", "ETF")
    setattr(data.report, field, value)
    data.use_report_conditions()
    with pytest.raises(StrategyConflict) as error:
        data.authorize("sell")
    assert error.value.code == "paper_signal_point_in_time_invalid"
    assert data.paper.mock_calls == []


def test_report_conditions_are_not_authorized_using_v1_rules() -> None:
    data = _Records("510300", "ETF")
    data.use_report_conditions()
    with pytest.raises(StrategyConflict) as error:
        data.authorize("buy")
    assert error.value.code == "report_condition_paper_execution_unsupported"
    assert data.paper.mock_calls == []
