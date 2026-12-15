"""Process-wide failure counts and redacted error traces."""

from __future__ import annotations

import logging
from collections import Counter
from threading import RLock
from traceback import walk_tb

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
