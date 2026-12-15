"""AKShare entry points shared by snapshot and disclosure adapters."""

from __future__ import annotations

from collections.abc import Callable
from time import sleep
from typing import TypeVar

from research_system.adapters.akshare.client import (
    fetch_with_retry,
    initialize_akshare_js_runtime,
)
from research_system.adapters.akshare.mapping import (
    coerce_numeric,
    normalize_ashare_symbol,
    normalize_value,
)

T = TypeVar("T")


def call_with_retry(func: Callable[[], T], *, retries: int = 3, delay_seconds: float = 1.0) -> T:
    return fetch_with_retry(func, attempts=retries, delay_seconds=delay_seconds, wait=sleep)


__all__ = [
    "call_with_retry",
    "coerce_numeric",
    "initialize_akshare_js_runtime",
    "normalize_ashare_symbol",
    "normalize_value",
]
