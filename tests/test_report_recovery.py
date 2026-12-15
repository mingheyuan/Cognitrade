from __future__ import annotations

from unittest.mock import Mock

import pytest

from research_system.strategies.jobs.recovery import (
    BatchHolding,
    ChildBatch,
    batch_terminal,
    recover_child_batch,
)


def failed_holding(symbol: str) -> BatchHolding:
    return {"symbol": symbol, "supported": True, "status": "failed", "report_available": False}


def test_terminal_batch_publishes_before_scheduling_selected_failures() -> None:
    child: ChildBatch = {
        "status": "completed_partial",
        "holdings": [
            failed_holding("A"), failed_holding("B"),
            {**failed_holding("C"), "report_available": True},
            {**failed_holding("D"), "supported": False},
            {**failed_holding("E"), "status": "completed"},
        ],
    }
    calls: list[str] = []

    def reserve(selection: list[str] | None) -> tuple[object, dict[str, str]]:
        assert selection == ["B", "C", "D", "E"]
        calls.append("reserve")
        return {}, {"B": "pin"}

    def publish(batch: ChildBatch, owned: dict[str, str]) -> None:
        assert batch is child and owned == {"B": "pin"}
        calls.append("publish")

    result, selected = recover_child_batch(
        child, ["B", "C", "D", "E"], record=lambda batch: calls.append("record"),
        wait=Mock(side_effect=AssertionError("terminal batch")), reserve=reserve, publish=publish,
    )
    assert result is None and selected == ["B"]
    assert calls == ["record", "reserve", "publish"]


def test_finish_in_progress_child_without_automatically_retrying() -> None:
    active: ChildBatch = {"status": "completed_partial", "holdings": [{**failed_holding("A"), "status": "running"}]}
    finished: ChildBatch = {"status": "completed_partial", "holdings": [failed_holding("A")]}
    assert not batch_terminal(active)
    wait = Mock(return_value=finished)
    publish = Mock()
    result, selected = recover_child_batch(
        active, None, record=Mock(side_effect=AssertionError("progress belongs to waiter")),
        wait=wait, reserve=Mock(return_value=({}, {"A": "pin"})), publish=publish,
    )
    assert result is finished and selected is None
    wait.assert_called_once_with()
    publish.assert_called_once_with(finished, {"A": "pin"})


@pytest.mark.parametrize("state,requested", [("cancelled", False), ("failed", True)])
def test_cancellation_never_creates_a_replacement_batch(state: str, requested: bool) -> None:
    cancelled: ChildBatch = {"status": state, "holdings": [failed_holding("A")], "cancel_requested": requested}
    publish = Mock()
    result, selected = recover_child_batch(
        cancelled, ["A"], record=Mock(), wait=Mock(), reserve=Mock(return_value=({}, {})), publish=publish,
    )
    assert result is cancelled and selected == ["A"]
    publish.assert_called_once_with(cancelled, {})
