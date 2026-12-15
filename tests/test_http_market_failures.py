"""HTTP fixtures preserve partial results, original error types and query windows."""

from __future__ import annotations

from datetime import date
from http.client import BadStatusLine
from time import monotonic
from unittest.mock import Mock, patch

import pytest
import requests

from research_system.adapters.vendors import efinance_capital_flow_adapter as flow
from research_system.adapters.vendors import efinance_market_adapter as market
from research_system.adapters.vendors import network_profile
from research_system.adapters.vendors.cninfo_notice_adapter import CninfoNoticeAdapter
from research_system.adapters.vendors.direct_http_market_adapter import (
    DirectHttpMarketAdapter,
)


def test_partial_disclosure_results_survive_a_missing_page(
    caplog: pytest.LogCaptureFixture,
) -> None:
    page = Mock(status_code=200)
    page.json.return_value = {
        "totalRecordNum": 2,
        "announcements": [
            {
                "announcementId": "21",
                "adjunctUrl": "finalpage/2026-01-01/21.PDF",
                "announcementTime": 1767225600000,
            }
        ],
    }
    get = Mock(side_effect=[page, TimeoutError("private upstream")])
    result = CninfoNoticeAdapter().search_public_documents(
        query="年报",
        start_date=date(2025, 12, 1),
        end_date=date(2026, 1, 2),
        deadline=monotonic() + 60,
        page_size=1,
        get=get,
    )
    assert [row["announcement_id"] for row in result["results"]] == ["21"]
    first, second = result["source_trace"]
    assert first["truncated"] is True
    assert second["error_type"] == "TimeoutError"
    assert second["page"] == 2
    assert "private upstream" not in repr(result) + caplog.text


def test_direct_http_exposes_only_the_ordered_failure_classes(
    caplog: pytest.LogCaptureFixture,
) -> None:
    errors = [
        TimeoutError("private upstream"),
        ConnectionError("private upstream"),
        ValueError("private upstream"),
    ]
    with (
        patch.object(requests, "get", side_effect=errors) as get,
        pytest.raises(ConnectionError) as caught,
    ):
        DirectHttpMarketAdapter().get_market_snapshot(
            symbol="600519.SH", start_date="20260101", end_date="20260301"
        )
    assert get.call_count == 3
    assert (
        str(caught.value)
        == "all direct HTTP market sources failed (TimeoutError,ConnectionError,ValueError)"
    )
    assert "private upstream" not in caplog.text


def test_historical_quote_error_does_not_allow_a_current_quote() -> None:
    sdk = Mock()
    failure = ConnectionError()
    sdk.stock.get_quote_history.side_effect = failure
    with (
        patch.object(market, "import_module", return_value=sdk),
        pytest.raises(ConnectionError) as caught,
    ):
        market.EFinanceMarketAdapter().get_market_snapshot(
            symbol="600519", start_date="20260101", end_date="20260301"
        )
    assert caught.value is failure
    sdk.stock.get_quote_snapshot.assert_not_called()


def test_optional_quote_and_valuation_fail_independently(
    caplog: pytest.LogCaptureFixture,
) -> None:
    sdk = Mock()
    sdk.stock.get_quote_snapshot.side_effect = TimeoutError("private upstream")
    sdk.stock.get_base_info.side_effect = ValueError("schema private upstream")
    with patch.object(market, "import_module", return_value=sdk):
        facts = market.EFinanceMarketAdapter().get_market_overview(
            symbol="600519", latest_bar={"close": 23.0}
        )
    assert facts["latest_price"] == 23
    assert facts["spot_found"] is True
    assert facts["valuation_found"] is False
    assert "private upstream" not in caplog.text
    assert "provider.efinance.quote" in caplog.text
    assert "provider.efinance.base" in caplog.text


def test_failed_capital_flow_requests_retain_the_bounded_error() -> None:
    failure = TimeoutError()
    sdk = Mock()
    sdk.stock.get_history_bill.side_effect = ValueError()
    with (
        patch.object(requests, "get", side_effect=failure),
        patch.object(flow, "import_module", return_value=sdk),
        pytest.raises(TimeoutError) as caught,
    ):
        flow.EFinanceCapitalFlowAdapter().get_capital_flow_snapshot(symbol="600519")
    assert caught.value is failure
    sdk.stock.get_history_bill.assert_called_once_with("600519")


def test_network_profile_accepts_a_malformed_http_status_as_a_failed_probe() -> None:
    with patch.object(
        network_profile, "urlopen", side_effect=BadStatusLine("private upstream")
    ) as probe:
        profile = network_profile.NetworkProfile().probe_defaults()
    assert probe.call_count == 3
    assert profile["domestic_reachable"] is False
    assert profile["overseas_reachable"] is False
    assert profile["domestic"][0]["error"] == "www.cninfo.com.cn: BadStatusLine"
    assert "private upstream" not in repr(profile)
