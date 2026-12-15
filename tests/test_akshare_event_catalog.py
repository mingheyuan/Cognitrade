from datetime import date
from unittest.mock import Mock, patch

import pytest

from research_system.adapters.akshare import events
from research_system.adapters.vendors import akshare_events_adapter


def test_event_catalog_export_identity() -> None:
    assert akshare_events_adapter.AkShareEventsAdapter is events.AkShareEventsAdapter
    assert akshare_events_adapter.CNINFO_QUERY_URL == events.CNINFO_QUERY_URL
    assert akshare_events_adapter.CNINFO_HEADERS is events.CNINFO_HEADERS


@pytest.mark.parametrize(
    ("total", "status"), [(0, "verified_empty"), (2, "incomplete")]
)
def test_event_catalog_compares_the_empty_page_with_the_requested_total(
    total: int, status: str
) -> None:
    session = Mock()
    session.post.return_value.json.return_value = {
        "totalAnnouncement": total,
        "announcements": [],
    }
    with (
        patch.object(events, "_ORG_ID_CACHE", {"600000": "fixture"}),
        patch("requests.Session", return_value=session),
    ):
        result = events.AkShareEventsAdapter().get_events_snapshot(
            symbol="600000.SH", as_of_date=date(2026, 9, 24)
        )
    assert result["observation_status"] == status
    assert result["recent_notices"] == []
    assert session.post.call_args.kwargs["data"]["stock"] == "600000,fixture"
    assert session.post.call_args.kwargs["data"]["column"] == "sse"
    session.close.assert_called_once()


def test_event_catalog_closes_a_failed_page() -> None:
    session = Mock()
    session.post.side_effect = TimeoutError("page")
    with (
        patch.object(events, "_ORG_ID_CACHE", {"430001": "fixture"}),
        patch("requests.Session", return_value=session),
        pytest.raises(TimeoutError, match="page"),
    ):
        events.AkShareEventsAdapter().get_events_snapshot(
            symbol="430001.BJ", as_of_date=date(2026, 9, 24)
        )
    session.close.assert_called_once()
