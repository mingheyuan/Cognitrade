"""Errors from endpoint-specific row queries, independent of dimension policy."""

from __future__ import annotations

import logging
from typing import Any, Protocol

from research_system.adapters.tushare.client import TushareClientError
from research_system.adapters.vendors.provider_execution import SourceFailure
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
        failure = SourceFailure.from_exception(exc, type(exc).__name__)
    else:
        return records
    raise failure


def record_query_failure(error: Exception) -> None:
    # Project a failed optional query without replacing its caller's diagnostic type.
    if not isinstance(error, ProviderError):
        error = SourceFailure.from_exception(error, type(error).__name__)
    _LOGGER.warning(
        "tushare.query failed reason=%s retryable=%s",
        error.reason_code,
        error.retryable,
    )
