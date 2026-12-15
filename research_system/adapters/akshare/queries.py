"""Typed errors for optional AKShare tables after their existing retry budget."""

from __future__ import annotations

import logging
from collections.abc import Callable
from time import sleep
from typing import TypeVar

from research_system.adapters.akshare.client import run_attempts
from research_system.adapters.vendors.provider_execution import (
    SourceFailure,
    classify_provider_exception,
    safe_provider_error_type,
)
from research_system.contracts.providers import ProviderError

_LOGGER = logging.getLogger(__name__)
T = TypeVar("T")

# A few tables project the original exception class or a redacted message
# into existing traces. Keep their transport and frame parsing failures distinct.
TABLE_ERRORS = (
    OSError,
    RuntimeError,
    ValueError,
    TypeError,
    LookupError,
    AttributeError,
    OverflowError,
    ImportError,
)


def table_failure(exc: Exception) -> ProviderError:
    if not isinstance(exc, ProviderError):
        reason = classify_provider_exception(exc)
        retryable = (
            reason in {"provider_unavailable", "rate_limited"}
            and safe_provider_error_type(exc) != "PermissionDenied"
        )
        exc = SourceFailure(reason, retryable, type(exc).__name__)
    return exc


def call_with_retry(func: Callable[[], T], *, retries: int, delay_seconds: float) -> T:
    return run_attempts(func, retries, delay_seconds, sleep, table_failure)


def record_table_failure(table: str, exc: Exception) -> ProviderError:
    failure = table_failure(exc)
    _LOGGER.warning(
        "akshare.%s failed reason=%s retryable=%s",
        table,
        failure.reason_code,
        failure.retryable,
    )
    return failure


def table_error_type(exc: ProviderError) -> str:
    return exc.error_type if isinstance(exc, SourceFailure) else type(exc).__name__
