from __future__ import annotations

from collections.abc import Mapping
from datetime import date
from unittest.mock import MagicMock, Mock, patch

import pytest
from sqlalchemy.exc import IntegrityError

from research_system.strategies.database import StrategyDatabase
from research_system.strategies.errors import StrategyConflict
from research_system.strategies.models import (
    PaperStrategyBinding,
    StrategyPaperOrder,
    StrategyVersion,
    TradeSignal,
)
from research_system.strategies.paper_execution import StrategyPaperExecutionService
from research_system.strategies.service import OwnerScope


class _Scenario:
    def __init__(self) -> None:
        db = MagicMock(spec=StrategyDatabase)
        self.session = db.session.return_value.__enter__.return_value
        self.session.scalar.return_value = None
        self.account = Mock()
        self.account.get_account.return_value = {"account_id": "paper"}
        self.account.get_portfolio.return_value = {
            "summary": {"equity": 1000},
            "positions": [],
        }
        self.account.market_data.get_live_quote.return_value = {"latest_price": 1}
        self.account.place_order.return_value = {
            "order_id": "paper-id",
            "status": "filled",
        }
        self.service = StrategyPaperExecutionService(db, paper_trading=self.account)
        self.context: dict[str, object] = {
            "binding": PaperStrategyBinding(id="binding", account_id="paper"),
            "version": StrategyVersion(id="version", strategy_id="strategy"),
            "signal": TradeSignal(
                id="signal", subject_code="510300", source_report_set_id="report"
            ),
            "asset_type": "exchange_fund",
            "order_type": None,
            "target_weight": 0.1,
            "execution_profile": {"model_id": "example"},
        }

    def submit(self, side: str) -> Mapping[str, object]:
        with patch.object(self.service, "_authorize", return_value=self.context):
            return self.service.submit(
                OwnerScope("t", "u", "actor"),
                binding_id="binding",
                signal_id="signal",
                side=side,
                quantity=100,
                client_order_id=" order ",
                technical_reason=" target_weight_rebalance ",
                trading_date=date(2026, 8, 4),
                order_type=" Market ",
            )


def _legacy_order() -> StrategyPaperOrder:
    return StrategyPaperOrder(
        id="row",
        client_order_id="order",
        binding_id="binding",
        signal_id="signal",
        side="buy",
        quantity=100,
        technical_reason="target_weight_rebalance",
        order_payload_json={"order_id": "old"},
    )


def test_legacy_replay_does_not_call_the_account_or_quotes() -> None:
    data = _Scenario()
    data.session.scalar.return_value = _legacy_order()
    replay = data.submit("buy")
    assert replay["idempotent_replay"] is True
    assert replay["paper_order"] == {"order_id": "old"}
    assert data.account.mock_calls == []


def test_exchange_trade_preserves_position_tolerance_and_raw_order_parameters() -> None:
    data = _Scenario()
    data.account.get_portfolio.return_value = {
        "summary": {"equity": 1000},
        "positions": [{"symbol": "510300", "market_value": 0.01}],
    }
    result = data.submit(" BUY ")
    assert result["idempotent_replay"] is False
    data.account.market_data.get_live_quote.assert_called_once_with(
        "510300", refresh=True
    )
    assert data.account.place_order.call_args.kwargs["order_type"] == " Market "
    assert data.account.place_order.call_args.kwargs["client_order_id"] == "order"
    stored = data.session.add.call_args_list[0].args[0]
    assert stored.order_payload_json["strategy_request"]["order_type"] == "market"
    assert stored.order_payload_json["strategy_request"]["side"] == "buy"
    assert stored.source_report_set_id == "report"
    event = data.session.add.call_args_list[1].args[0]
    assert event.event_type == "paper_order_submitted"
    assert event.payload_json["paper_order_id"] == "paper-id"


def test_position_above_tolerance_rejects_before_placing_order() -> None:
    data = _Scenario()
    data.account.get_portfolio.return_value = {
        "summary": {"equity": 1000},
        "positions": [{"symbol": "510300", "market_value": 0.02}],
    }
    with pytest.raises(StrategyConflict) as error:
        data.submit("buy")
    assert error.value.code == "paper_target_weight_exceeded"
    assert error.value.details["current_value"] == 0.02
    data.account.place_order.assert_not_called()


@pytest.mark.parametrize(
    ("side", "kind", "field"),
    [("buy", "nav_subscribe", "amount"), ("sell", "nav_redeem", "shares")],
)
def test_otc_amount_or_shares_never_requests_exchange_quote(
    side: str, kind: str, field: str
) -> None:
    data = _Scenario()
    data.context.update(asset_type="otc_fund", order_type=kind)
    data.submit(side)
    params = data.account.place_order.call_args.kwargs
    assert params["order_type"] == kind
    assert params[field] == 100.0
    assert set(params) & {"amount", "shares"} == {field}
    data.account.market_data.get_live_quote.assert_not_called()
    assert data.account.get_portfolio.call_count == int(side == "buy")


def test_unique_conflict_replays_without_placing_another_order() -> None:
    data = _Scenario()
    data.session.scalar.side_effect = [None, None, _legacy_order()]
    data.session.flush.side_effect = IntegrityError("duplicate", {}, ValueError())
    result = data.submit("buy")
    assert result["idempotent_replay"] is True
    assert result["paper_order"] == {"order_id": "old"}
    data.account.place_order.assert_called_once()


def test_integrity_error_without_a_matching_order_preserves_the_original_error() -> (
    None
):
    data = _Scenario()
    cause = IntegrityError("write", {}, ValueError())
    data.session.flush.side_effect = cause
    with pytest.raises(IntegrityError) as error:
        data.submit("sell")
    assert error.value is cause
    data.account.place_order.assert_called_once()
