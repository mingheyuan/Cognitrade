from threading import Event
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from domain_packs.finance_ashare.subagents import uzi_llm_support as support
from research_system.runtime.providers.errors import LLMProviderError


class RequestClock:
    def __init__(self) -> None:
        self.now = 100.0
        self.waits: list[float] = []

    def sleep(self, seconds: float) -> None:
        self.waits.append(seconds)
        self.now += seconds


class RecoveringProvider:
    def __init__(self, clock: RequestClock) -> None:
        self.clock = clock
        self.settings = SimpleNamespace(
            uzi_llm_request_timeout_seconds=10.0,
            uzi_llm_max_concurrency=1,
            uzi_llm_transient_retries=1,
        )
        self.attempts: list[dict[str, object]] = []
        self.last_call_metadata = {
            "provider": "offline",
            "internal": "ignored",
            "turn_id": "turn",
        }

    def parse_cancellable(self, **options: object) -> str:
        self.attempts.append(options)
        if len(self.attempts) == 1:
            self.clock.now += 9
            raise LLMProviderError("Error code: 503")
        return "completed"


def test_whole_stage_budget_survives_retry_and_the_slot_is_released() -> None:
    clock = RequestClock()
    provider = RecoveringProvider(clock)
    events: list[tuple[str, int]] = []

    def progress(payload: dict[str, object]) -> None:
        phase = str(payload["request_phase"])
        events.append((phase, support.uzi_request_semaphore(1).active))

    with (
        patch.object(support, "monotonic", lambda: clock.now),
        patch.object(support, "random", return_value=0.0),
        patch.object(support, "sleep", clock.sleep),
    ):
        result = support.parse_uzi_structured(
            provider, progress_callback=progress, deadline_at=118.0
        )
    assert result == "completed"
    assert events == [
        ("queued", 0),
        ("requesting", 1),
        ("failed", 0),
        ("backoff", 0),
        ("queued", 0),
        ("requesting", 1),
        ("completed", 0),
    ]
    assert clock.waits == [2.0]
    assert [options["deadline_at"] for options in provider.attempts] == [118.0, 118.0]
    assert [options["timeout_seconds"] for options in provider.attempts] == [10.0, 7.0]
    assert all(options["max_retries"] == 0 for options in provider.attempts)


def test_deadline_during_backoff_keeps_the_original_failure_as_cause() -> None:
    clock = RequestClock()
    provider = RecoveringProvider(clock)
    with (
        patch.object(support, "monotonic", lambda: clock.now),
        patch.object(support, "random", return_value=0.0),
        patch.object(support, "sleep", clock.sleep),
        pytest.raises(support.UziRequestDeadline) as failure,
    ):
        support.parse_uzi_structured(provider, deadline_at=110)
    assert isinstance(failure.value.__cause__, LLMProviderError)
    assert len(provider.attempts) == 1
    assert clock.waits == [1.0]
    assert support.uzi_request_semaphore(1).active == 0


def test_progress_can_cancel_between_admission_and_transport() -> None:
    cancellation = Event()
    provider = RecoveringProvider(RequestClock())
    phases: list[str] = []

    def progress(payload: dict[str, object]) -> None:
        phases.append(str(payload["request_phase"]))
        if phases[-1] == "requesting":
            cancellation.set()

    with pytest.raises(support.UziRequestCancelled):
        support.parse_uzi_structured(
            provider, cancellation=cancellation, progress_callback=progress
        )
    assert phases == ["queued", "requesting", "cancelled"]
    assert provider.attempts == []
    assert support.uzi_request_semaphore(1).active == 0


def test_request_progress_only_exposes_selected_metadata() -> None:
    seen: list[dict[str, object]] = []
    provider = SimpleNamespace(
        parse=lambda: 3,
        last_call_metadata={
            "provider": "offline",
            "model": 17,
            "turn_id": "turn",
            "private_note": "omitted",
            "request_trace": {"attempt": 1},
        },
    )
    result = support.parse_uzi_structured(
        provider,
        reasoning_effort="high",
        validation_context={"a": 1},
        progress_callback=seen.append,
    )
    assert result == 3
    final = seen[-1]["request_timing"]
    assert isinstance(final, dict)
    assert final["sdk_provider"] == "offline"
    assert final["sdk_turn_id"] == "turn"
    assert final["sdk_request_trace"] == {"attempt": 1}
    assert "sdk_private_note" not in final
    assert "sdk_model" not in final
