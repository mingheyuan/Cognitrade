"""Existing AKShare concurrency guard and retry schedule."""

from __future__ import annotations

import logging
from collections.abc import Callable
from importlib import import_module
from itertools import count
from threading import Lock
from time import sleep
from typing import TypeVar

_LOGGER = logging.getLogger(__name__)
_FAILURES = count(1)
T = TypeVar("T")

_AKSHARE_JS_RUNTIME_LOCK = Lock()
_AKSHARE_JS_RUNTIME_READY = False


def initialize_akshare_js_runtime() -> None:
    """Initialize AKShare's embedded V8 runtime before concurrent collectors run.

    Several AKShare endpoints construct ``py_mini_racer.MiniRacer`` lazily.  The
    native runtime's first initialization is not thread-safe on macOS, so two
    snapshot workers reaching it together can terminate the entire process.
    Warming it once on the caller thread keeps the collectors parallel while
    making that one-time initialization deterministic.
    """

    global _AKSHARE_JS_RUNTIME_READY
    if _AKSHARE_JS_RUNTIME_READY:
        return
    with _AKSHARE_JS_RUNTIME_LOCK:
        if _AKSHARE_JS_RUNTIME_READY:
            return
        try:
            runtime = import_module("py_mini_racer").MiniRacer()
            runtime.eval("1 + 1")
        except (ImportError, OSError) as exc:
            # AKShare versions without the optional JS runtime do not need the
            # warm-up. Endpoint-level errors remain visible to provider traces.
            _LOGGER.warning("akshare.js initialization unavailable type=%s", type(exc).__name__)
        _AKSHARE_JS_RUNTIME_READY = True


def call_with_retry(func: Callable[[], T], *, retries: int = 3, delay_seconds: float = 1.0) -> T:
    return fetch_with_retry(func, attempts=retries, delay_seconds=delay_seconds, wait=sleep)


def fetch_with_retry(
    fetch: Callable[[], T], *, attempts: int, delay_seconds: float, wait: Callable[[float], None]
) -> T:
    return run_attempts(fetch, attempts, delay_seconds, wait, lambda error: error)


def run_attempts(
    fetch: Callable[[], T],
    attempts: int,
    delay_seconds: float,
    wait: Callable[[float], None],
    on_exhaustion: Callable[[Exception], Exception],
) -> T:
    last_error: Exception | None = None
    for attempt in range(attempts):
        try:
            result = fetch()
        except Exception as exc:  # noqa: BLE001 - AKShare endpoints expose heterogeneous SDK and HTTP failures
            _LOGGER.error("akshare.fetch failed type=%s count=%d", type(exc).__name__, next(_FAILURES))
            last_error = exc
            if attempt == attempts - 1:
                break
            wait(delay_seconds * (attempt + 1))
        else:
            return result
    assert last_error is not None
    raise on_exhaustion(last_error)
