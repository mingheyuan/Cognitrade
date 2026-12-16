"""Process-wide failure counts and redacted error traces."""

from __future__ import annotations

import logging
from collections import Counter
from collections.abc import Iterator
from contextlib import contextmanager
from threading import RLock
from traceback import walk_tb
from typing import Literal

_LOCK_GUARD = RLock()
_FAILURE_COUNTS: Counter[str] = Counter()
_LOGGER = logging.getLogger("research_system.runtime.event_store")


def record_runtime_failure(operation: str, error: BaseException) -> None:
    """Log a process-local count and stack without prompts, URLs or raw provider errors."""
    with _LOCK_GUARD:
        _FAILURE_COUNTS[operation] += 1
        count = _FAILURE_COUNTS[operation]
    frames = " -> ".join(
        f"{frame.f_code.co_name}:{line}" for frame, line in walk_tb(error.__traceback__)
    )
    _LOGGER.error(
        "%s failed type=%s count=%d frames=%s",
        operation,
        type(error).__name__,
        count,
        frames,
        stacklevel=2,
    )


OptionalOperation = Literal[
    "agent.answer",
    "agent.clarification",
    "backtest.heartbeat",
    "backtest.recovery",
    "codex.interrupt",
    "graph.terminal_event",
    "holdings.cancel_child",
    "memory.expire",
    "reports.schedule",
    "runs.notify_chat",
    "securities.catalog",
    "securities.market",
    "snapshots.observe",
    "subscriptions.tick",
    "telemetry.detach",
    "telemetry.emit",
    "telemetry.end_span",
    "telemetry.flush_provider",
    "telemetry.project_fields",
    "telemetry.rollback_provider",
    "telemetry.start_span",
    "uzi.request_progress",
    "uzi.stage_progress",
]


@contextmanager
def isolate_optional_operation(operation: OptionalOperation) -> Iterator[None]:
    """Isolate one optional call. Keep the owning task and its cleanup outside this scope."""
    try:
        yield
    except Exception as exc:  # noqa: BLE001 - A failed optional I/O or background action must leave its owning task running.
        record_runtime_failure(operation, exc)
