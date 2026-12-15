"""Check that incomplete web data never replaces higher-priority evidence."""

from __future__ import annotations

from unittest.mock import Mock, patch

import pytest

from research_system.adapters.vendors.provider_execution import (
    SourceFailure,
    query_provider,
)
from research_system.adapters.vendors.uzi_global_peer_adapter import (
    YahooGlobalPeerProvider,
    apply_comparison_fx,
)
from research_system.contracts.providers import ProviderError


def test_sdk_failure_sanitizes_permission_details(
    caplog: pytest.LogCaptureFixture,
) -> None:
    loader = Mock(side_effect=Exception("permission denied upstream-token"))
    with pytest.raises(SourceFailure) as caught:
        query_provider("yahoo.profile", loader)
    assert caught.value.error_type == "PermissionDenied"
    assert caught.value.reason_code == "provider_unavailable"
    assert caught.value.retryable is False
    assert caught.value.__context__ is None
    assert "upstream-token" not in str(caught.value) + caplog.text
    assert "provider.yahoo.profile failed type=Exception count=" in caplog.text
    loader.assert_called_once_with()


def test_explicit_provider_error_keeps_its_original_classification() -> None:
    original = ProviderError("no_data", False)
    with pytest.raises(ProviderError) as caught:
        query_provider("yahoo.profile", Mock(side_effect=original))
    assert caught.value is original


def test_failed_profile_cannot_be_used_as_a_screening_input(
    caplog: pytest.LogCaptureFixture,
) -> None:
    sdk = Mock()
    sdk.Ticker.side_effect = TimeoutError("private upstream")
    provider = YahooGlobalPeerProvider(session=Mock(), yf_module=sdk)
    assert provider.profile("x") == {"symbol": "X"}
    assert provider.discover("x") == []
    sdk.screen.assert_not_called()
    assert "private upstream" not in caplog.text


def test_screen_failure_retains_market_cap_ordering_and_size(
    caplog: pytest.LogCaptureFixture,
) -> None:
    sdk = Mock()
    sdk.Ticker.return_value.info = {"industry": "Homebuilding"}
    sdk.screen.side_effect = ValueError("schema private upstream")
    provider = YahooGlobalPeerProvider(session=Mock(), yf_module=sdk)
    assert provider.discover("x", limit=6) == []
    sdk.screen.assert_called_once_with(
        sdk.EquityQuery.return_value,
        size=30,
        sortField="intradaymarketcap",
        sortAsc=False,
    )
    assert "reason=parse_failed" in caplog.text
    assert "private upstream" not in caplog.text


def test_unavailable_timeseries_preserves_preferred_periods() -> None:
    session = Mock()
    session.get.side_effect = TimeoutError("private upstream")
    provider = YahooGlobalPeerProvider(session=session, yf_module=Mock())
    preferred = {"periods": {"2025-12-31": {"revenue": 5}}}
    with patch(
        "research_system.adapters.vendors.tushare_global_financials.collect_preferred_global_financials",
        return_value=preferred,
    ):
        assert provider.financials("X") is preferred
    assert provider.source_trace == [
        {
            "source_id": "yahoo",
            "symbol": "X",
            "status": "provider_unavailable",
            "error_type": "TimeoutError",
        }
    ]


def test_unavailable_rates_are_queried_once_and_leave_original_amounts() -> None:
    fx = Mock()
    fx.rates.side_effect = ConnectionError("private upstream")
    financials = {"currency": "EUR", "periods": {"2025-12-31": {"revenue": 31}}}
    peer = {"symbol": "Y", "financials": financials}
    comparison = apply_comparison_fx(
        {"target": {"symbol": "X", "financials": financials}, "peers": [peer]}, fx
    )
    fx.rates.assert_called_once_with("EUR", "USD")
    assert comparison["fx_currencies"] == []
    assert comparison["target"]["financials"] == financials
    assert comparison["peers"] == [peer]
