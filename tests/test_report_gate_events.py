from __future__ import annotations

import sys
from collections.abc import Callable, Mapping, Sequence
from datetime import date
from types import SimpleNamespace
from unittest.mock import Mock, patch

import pytest

from research_system.strategies.backtesting.hikyuu_signal_engine import (
    report_gate_signal_events,
)


class _Signal:
    def __init__(
        self, calculate: Callable[[_Signal, object], None], *, name: str
    ) -> None:
        assert name == "CognitradeReportGateMA"
        self.calculate = calculate
        self.buys: set[date] = set()
        self.sells: set[date] = set()

    def set_param(self, name: str, value: bool) -> None:
        assert (name, value) == ("alternate", False)

    @property
    def to(self) -> list[SimpleNamespace]:
        return self.records

    @to.setter
    def to(self, records: list[SimpleNamespace]) -> None:
        self.records = records
        self.calculate(self, records)

    def _add_buy_signal(self, day: date) -> None:
        self.buys.add(day)

    def _add_sell_signal(self, day: date) -> None:
        self.sells.add(day)

    def should_buy(self, day: date) -> bool:
        return day in self.buys

    def should_sell(self, day: date) -> bool:
        return day in self.sells


def _events(
    state: str, expiration: str | None, effective: str
) -> Sequence[Mapping[str, object]]:
    hku = Mock()
    hku.crtSG = _Signal
    days = [date(2026, 3, n) for n in range(2, 7)]
    hku.Stock.return_value.get_kdata.return_value = [
        SimpleNamespace(datetime=day) for day in days
    ]
    hku.MA.side_effect = [[1, 2, 3, 1, 2], [1, 1, 2, 2, 1]]
    with (
        patch.dict(sys.modules, {"hikyuu": hku}),
        patch("importlib.metadata.version", return_value="test"),
    ):
        result = report_gate_signal_events(
            symbol="600001",
            name="example",
            asset_type="stock",
            bars=[
                {"date": day.isoformat(), "open": 10, "high": 11, "low": 8, "close": 9}
                for day in days
            ],
            signals=[
                {
                    "id": "latest",
                    "source_report_set_id": "r2",
                    "revision": 2,
                    "effective_from": effective,
                    "expires_after": expiration,
                    "state": state,
                },
                {
                    "id": "prior",
                    "source_report_set_id": "r1",
                    "revision": 1,
                    "effective_from": effective,
                    "state": "BLOCKED",
                },
            ],
            fast_period=2,
            slow_period=3,
        )
    events: Sequence[Mapping[str, object]] = result["events"]
    return events


def test_report_revision_and_expiry_date_are_inclusive() -> None:
    buy, sell = _events("ALLOW_BUY", "2026-03-03", "2026-03-03")
    assert buy == {
        "date": "2026-03-03",
        "side": "buy",
        "state": "ALLOW_BUY",
        "signal_id": "latest",
        "source_report_set_id": "r2",
        "expired": False,
        "technical_reason": "ma2_cross_above_ma3",
    }
    assert sell == {
        "date": "2026-03-05",
        "side": "sell",
        "state": "BLOCKED",
        "signal_id": "latest",
        "source_report_set_id": "r2",
        "expired": True,
        "technical_reason": "ma2_cross_below_ma3",
    }


def test_first_avoid_has_priority_over_a_simultaneous_downward_cross() -> None:
    (sell,) = _events("AVOID", None, "2026-03-05")
    assert sell["signal_id"] == "latest"
    assert sell["date"] == "2026-03-05"
    assert sell["technical_reason"] == "report_gate_avoid"


def test_ongoing_avoid_does_not_repeat_the_transition_reason() -> None:
    actions = _events("AVOID", None, "2026-03-03")
    assert [(row["date"], row["technical_reason"]) for row in actions] == [
        ("2026-03-03", "report_gate_avoid"),
        ("2026-03-05", "ma2_cross_below_ma3"),
    ]


def test_future_report_is_not_attached_to_an_earlier_market_event() -> None:
    (sell,) = _events("BLOCKED", None, "2026-03-06")
    assert sell == {
        "date": "2026-03-05",
        "side": "sell",
        "state": "BLOCKED",
        "signal_id": None,
        "expired": True,
        "technical_reason": "ma2_cross_below_ma3",
    }


def test_empty_series_is_not_a_successful_empty_result() -> None:
    with (
        patch.dict(sys.modules, {"hikyuu": Mock()}),
        pytest.raises(RuntimeError, match="requires bars"),
    ):
        report_gate_signal_events(
            symbol="600001",
            name="example",
            asset_type="stock",
            bars=[],
            signals=[],
            fast_period=2,
            slow_period=3,
        )
