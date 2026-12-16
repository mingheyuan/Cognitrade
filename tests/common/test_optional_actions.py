"""Check the shared boundary for noncritical work, including task cancellation."""

from __future__ import annotations

import logging
from contextlib import contextmanager
from typing import TYPE_CHECKING, get_args
from unittest.mock import Mock

import pytest

from research_system.common import isolate_optional_operation
from research_system.common.failures import OptionalOperation

if TYPE_CHECKING:
    from collections.abc import Iterator


@pytest.mark.parametrize("operation", get_args(OptionalOperation))
def test_optional_failure_preserves_label_and_redacts_message(
    operation: OptionalOperation, caplog: pytest.LogCaptureFixture
) -> None:
    events: list[str] = []

    def failing() -> None:
        events.append("entered")
        raise OSError("must stay private")

    with caplog.at_level(logging.ERROR, logger="research_system.runtime.event_store"):
        for _ in range(2):
            with isolate_optional_operation(operation):
                failing()
            events.append("continued")
    assert events == ["entered", "continued", "entered", "continued"]
    records = [r for r in caplog.records if r.name == "research_system.runtime.event_store"]
    assert len(records) == 2
    counts: list[int] = []
    for record in records:
        text = record.getMessage()
        assert text.startswith(f"{operation} failed type=OSError count=")
        assert "failing:" in text and "must stay private" not in text
        counts.append(int(text.split("count=")[1].split()[0]))
    assert counts[1] == counts[0] + 1


def test_successful_return_is_preserved(caplog: pytest.LogCaptureFixture) -> None:
    answer = object()

    def resolve() -> object:
        with isolate_optional_operation("agent.answer"):
            return answer
        pytest.fail("successful completion should return directly")

    assert resolve() is answer
    assert not caplog.records


def test_session_exits_before_failed_heartbeat_is_recorded(monkeypatch: pytest.MonkeyPatch) -> None:
    events: list[str] = []
    failure = OSError("commit failed")

    @contextmanager
    def session() -> Iterator[None]:
        events.append("enter")
        yield
        events.append("commit")
        raise failure

    def record(operation: str, error: BaseException) -> None:
        assert error is failure
        events.append(operation)

    monkeypatch.setattr("research_system.common.failures.record_runtime_failure", record)
    with isolate_optional_operation("backtest.heartbeat"), session():
        events.append("write")
    events.append("wait")
    assert events == ["enter", "write", "commit", "backtest.heartbeat", "wait"]


def test_interrupt_propagates_without_recording(monkeypatch: pytest.MonkeyPatch) -> None:
    record = Mock()
    monkeypatch.setattr("research_system.common.failures.record_runtime_failure", record)
    with pytest.raises(KeyboardInterrupt), isolate_optional_operation("subscriptions.tick"):
        raise KeyboardInterrupt
    record.assert_not_called()
