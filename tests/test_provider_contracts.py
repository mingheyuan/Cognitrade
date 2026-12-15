"""Offline checks at the SDK/chain boundary."""

from __future__ import annotations

from typing import Any
from unittest.mock import patch

import pytest

from research_system.adapters.vendors.provider_execution import (
    RegisteredProvider,
    execute_provider_chain,
)
from research_system.adapters.vendors.provider_registry import ProviderSpec
from research_system.contracts.providers import Provider, ProviderError, ProviderRequest

REQUEST = ProviderRequest("quote", "tushare", 0)
PREFERRED = ProviderSpec("quote", "tushare", "first", ("cn",), ("market",), "sdk")
SECOND = ProviderSpec("partner", "akshare", "second", ("cn",), ("market",), "sdk")


@pytest.mark.parametrize(
    ("message", "reason", "retryable"),
    [
        ("not found", "no_data", False),
        ("429", "rate_limited", True),
        ("无权限", "provider_unavailable", False),
        ("invalid JSON", "parse_failed", False),
        ("upstream unavailable", "provider_unavailable", True),
    ],
)
def test_sdk_error_contains_only_operational_metadata(
    message: str, reason: str, retryable: bool, caplog: pytest.LogCaptureFixture
) -> None:
    def fetch() -> None:
        raise RuntimeError(f"{message} /?key=private-token")

    provider: Provider = RegisteredProvider({"quote": fetch}, bounded=False)
    with pytest.raises(ProviderError) as caught:
        provider.fetch(REQUEST)
    failure = caught.value
    assert failure.reason_code == reason
    assert failure.retryable is retryable
    assert str(failure) == reason
    assert failure.__context__ is None
    assert "private-token" not in caplog.text
    assert "provider.fetch failed type=RuntimeError count=" in caplog.text


def test_no_adapter_and_empty_response_are_distinct() -> None:
    with pytest.raises(ProviderError) as caught:
        RegisteredProvider({}, False).fetch(REQUEST)
    assert caught.value.reason_code == "provider_unavailable"
    assert not caught.value.retryable
    result = RegisteredProvider({"quote": lambda: None}, False).fetch(REQUEST)
    assert result.request == REQUEST
    assert result.facts == {}


def test_worker_forwards_rejection_without_losing_public_trace() -> None:
    def denied() -> dict[str, Any]:
        raise PermissionError("permission denied /?key=private-token")

    with patch("research_system.adapters.vendors.uzi_request_timeout.remaining_request_budget", return_value=5):
        result = execute_provider_chain(
            providers=[PREFERRED, SECOND],
            loaders={"quote": denied, "partner": lambda: {"close": 7}},
            bounded_loaders=True,
        )
    assert result.trace[0] == {
        "provider_id": "quote",
        "source_id": "tushare",
        "chain_position": 0,
        "status": "provider_unavailable",
        "error_type": "PermissionDenied",
    }
    assert result.provider == SECOND
    assert result.fallback_applied
    assert result.facts == {"close": 7, "availability": "available"}


def test_expired_budget_does_not_start_a_loader() -> None:
    calls: list[str] = []

    def fetch() -> dict[str, Any]:
        calls.append("quote")
        return {"close": 7}

    with patch(
        "research_system.adapters.vendors.uzi_request_timeout.remaining_request_budget", return_value=0.1
    ):
        result = execute_provider_chain(providers=[PREFERRED], loaders={"quote": fetch}, bounded_loaders=True)
    assert calls == []
    assert result.trace[0]["error_type"] == "TimeoutError"
    assert result.availability == "provider_unavailable"


def test_lower_source_contributes_only_missing_fields_with_provenance() -> None:
    first = {"quote": {"close": 7, "adjust": ""}}
    second = {
        "quote": {"close": 8, "adjust": "qfq", "volume": 4, "_field_provenance": {"volume": {"api": "day"}}}
    }
    result = execute_provider_chain(
        providers=[PREFERRED, SECOND],
        loaders={"quote": lambda: first, "partner": lambda: second},
        merge_preferred=True,
    )
    assert result.provider == PREFERRED
    assert result.facts["quote"] == {"close": 7, "adjust": "", "volume": 4}
    assert result.field_sources["quote.volume"] == {"provider": "partner", "api": "day"}
    assert result.contributing_provider_ids == {"quote", "partner"}
    assert result.fallback_applied
    assert "_field_provenance" in second["quote"]
