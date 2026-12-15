"""Errors from endpoint-specific row queries, independent of dimension policy."""

from __future__ import annotations

import logging
from typing import Any, Protocol

from research_system.adapters.tushare.client import TushareClientError
from research_system.adapters.vendors.provider_execution import (
    SourceFailure,
    classify_provider_exception,
    safe_provider_error_type,
)
from research_system.contracts.providers import ProviderError

_LOGGER = logging.getLogger(__name__)

# Includes HTTP timeouts and permission failures (OSError), schema and
# pagination errors, and unavailable optional SDK dependencies.
_ROW_ERRORS = (
    OSError,
    TushareClientError,
    ValueError,
    TypeError,
    LookupError,
    OverflowError,
    ImportError,
)
QUERY_ERRORS = (*_ROW_ERRORS, ProviderError)
Rows = list[dict[str, object]]


class RowSource(Protocol):
    def rows(self, api: str, **params: Any) -> Rows: ...


def query_rows(source: RowSource, api: str, **params: Any) -> Rows:
    """Translate SDK failures once without retaining the query or credentials."""
    try:
        records = source.rows(api, **params)
    except _ROW_ERRORS as exc:
        failure = _row_failure(exc)
    else:
        return records
    raise failure


def _row_failure(exc: Exception) -> SourceFailure:
    reason = classify_provider_exception(exc)
    retryable = (
        reason in {"provider_unavailable", "rate_limited"}
        and safe_provider_error_type(exc) != "PermissionDenied"
    )
    return SourceFailure(reason, retryable, type(exc).__name__)


def record_query_failure(error: Exception) -> None:
    # Project a failed optional query without replacing its caller's diagnostic type.
    if not isinstance(error, ProviderError):
        error = _row_failure(error)
    _LOGGER.warning(
        "tushare.query failed reason=%s retryable=%s",
        error.reason_code,
        error.retryable,
    )
