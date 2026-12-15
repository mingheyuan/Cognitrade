"""Row-level failures retain the caller's empty-vs-failed distinction."""

from __future__ import annotations

from unittest.mock import Mock

import pytest

from research_system.adapters.tushare.client import TushareClientError
from research_system.adapters.tushare.queries import query_rows, record_query_failure
from research_system.adapters.vendors.provider_execution import SourceFailure
from research_system.contracts.providers import ProviderError


@pytest.mark.parametrize(
    ("error", "code", "retryable"),
    [
        (TimeoutError("private-query"), "provider_unavailable", True),
        (PermissionError("permission denied private-query"), "provider_unavailable", False),
        (TushareClientError("rate limit private-query"), "rate_limited", True),
        (ValueError("invalid json private-query"), "parse_failed", False),
        (LookupError("no data private-query"), "no_data", False),
    ],
)
def test_query_translates_upstream_failure_without_retaining_sensitive_details(
    error: Exception, code: str, retryable: bool, caplog: pytest.LogCaptureFixture
) -> None:
    q = Mock()
    q.rows.side_effect = error
    with pytest.raises(SourceFailure) as caught:
        query_rows(q, "margin_detail", ts_code="000001.SZ")
    failure = caught.value
    assert failure.reason_code == code
    assert failure.retryable is retryable
    assert failure.error_type == type(error).__name__
    assert failure.__context__ is None
    record_query_failure(failure)
    assert "private-query" not in str(failure)
    assert "private-query" not in caplog.text
    assert f"reason={code}" in caplog.text
    q.rows.assert_called_once_with("margin_detail", ts_code="000001.SZ")


def test_typed_failure_is_not_translated_twice() -> None:
    q = Mock()
    original = ProviderError("parse_failed", False)
    q.rows.side_effect = original
    with pytest.raises(ProviderError) as caught:
        query_rows(q, "fund_basic", optional=True)
    assert caught.value is original


@pytest.mark.parametrize("rows", [[], [{"amount": None}], [{"amount": 0}]])
def test_success_keeps_exact_records(rows: list[dict[str, object]]) -> None:
    q = Mock()
    q.rows.return_value = rows
    assert query_rows(q, "fund_portfolio", paginate=True) is rows
    q.rows.assert_called_once_with("fund_portfolio", paginate=True)
