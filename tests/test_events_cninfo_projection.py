"""Tests for 15_events CNINFO orgId lookup, pagination, native projection, and verified zero-hit contracts."""
from __future__ import annotations

from datetime import date, datetime, timezone
from zoneinfo import ZoneInfo

import pytest

from research_system.adapters.vendors import akshare_events_adapter as adapter_mod
from research_system.adapters.vendors.akshare_events_adapter import AkShareEventsAdapter
from research_system.market_data.native_field_contracts import (
    native_allowed_empty_fields,
    native_field_quality,
)


def _ts_ms(iso_day: str) -> int:
    dt = datetime.fromisoformat(f"{iso_day}T09:00:00").replace(tzinfo=ZoneInfo("Asia/Shanghai"))
    return int(dt.timestamp() * 1000)


class _FakeResponse:
    def __init__(self, payload: dict):
        self._payload = payload

    def raise_for_status(self) -> None:
        return None

    def json(self) -> dict:
        return self._payload


def test_cninfo_adapter_uses_org_id_paginates_and_projects_native_fields(monkeypatch):
    calls: list[dict] = []

    class FakeSession:
        def get(self, url, **_kwargs):
            assert "szse_stock.json" in url
            return _FakeResponse({"stockList": [{"code": "002371", "orgId": "9900006137"}]})

        def post(self, url, *, data, **_kwargs):
            calls.append(dict(data))
            assert data["stock"] == "002371,9900006137"
            assert data["pageSize"] == 30
            assert data["isHLtitle"] == "false"
            if data["pageNum"] == 1:
                return _FakeResponse({
                    "totalAnnouncement": 2,
                    "announcements": [
                        {
                            "announcementId": "1001",
                            "secCode": "002371",
                            "announcementTime": _ts_ms("2026-09-20"),
                            "announcementTitle": "关于收购子公司100%股权的公告",
                            "adjunctUrl": "finalpage/2026-09-20/1001.PDF",
                        },
                        {
                            "announcementId": "9999",
                            "secCode": "000001",
                            "announcementTime": _ts_ms("2026-09-20"),
                            "announcementTitle": "其他公司立案风险提示",
                            "adjunctUrl": "finalpage/2026-09-20/9999.PDF",
                        },
                    ],
                })
            return _FakeResponse({
                "totalAnnouncement": 2,
                "announcements": [
                    {
                        "announcementId": "1002",
                        "secCode": "002371",
                        "announcementTime": _ts_ms("2026-08-26"),
                        "announcementTitle": "2026年半年度报告",
                        "adjunctUrl": "finalpage/2026-08-26/1002.PDF",
                    },
                ],
            })

        def close(self) -> None:
            return None

    monkeypatch.setattr(adapter_mod, "_ORG_ID_CACHE", {})
    monkeypatch.setattr(adapter_mod.requests, "Session", FakeSession)

    facts = AkShareEventsAdapter().get_events_snapshot(
        symbol="002371.SZ", as_of_date=date(2026, 9, 24)
    )
    assert len(calls) == 2
    assert facts["disclosures_count"] == 2
    assert len(facts["recent_notices"]) == 2
    assert len(facts["event_timeline"]) == 2
    assert facts["event_timeline"][0].startswith("2026-09-20 · 关于收购子公司100%股权")
    assert len(facts["catalyst"]) == 1
    assert facts["warnings"] == []
    assert facts["events_query_coverage"]["catalog_complete"] is True
    assert facts["events_query_coverage"]["signal_extraction_complete"] is True

    # Native field contract: warnings=[] is verified zero-hit, NOT a gap!
    allowed = native_allowed_empty_fields("15_events", {"raw": facts})
    assert allowed == {"warnings": "events_verified_no_warning_keyword_match"}
    quality = native_field_quality("15_events", {"raw": facts})
    assert "warnings" not in quality["missing_optional"]
    assert "catalyst" not in quality["missing_optional"]
    assert "disclosures_count" not in quality["missing_optional"]
    assert "event_timeline" not in quality["missing_optional"]
    assert quality["missing_optional"] == ["recent_news"]
    assert quality["empty_value_policy"] == "events_query_proof_v1"


def test_unverified_empty_warnings_remain_a_gap():
    unverified = {
        "disclosures_count": 2,
        "event_timeline": ["2026-09-20 · 公告"],
        "catalyst": [],
        "warnings": [],
    }
    assert native_allowed_empty_fields("15_events", {"raw": unverified}) == {}
    quality = native_field_quality("15_events", {"raw": unverified})
    assert "catalyst" in quality["missing_optional"]
    assert "warnings" in quality["missing_optional"]
    assert quality["empty_value_policy"] == "native_uzi"


def test_missing_org_id_fails_shut_instead_of_returning_fake_zero(monkeypatch):
    class FakeSession:
        def get(self, _url, **_kwargs):
            return _FakeResponse({"stockList": [{"code": "000001", "orgId": "9900000001"}]})

        def close(self) -> None:
            return None

    monkeypatch.setattr(adapter_mod, "_ORG_ID_CACHE", {})
    monkeypatch.setattr(adapter_mod.requests, "Session", FakeSession)

    with pytest.raises(ValueError, match="orgId not found"):
        AkShareEventsAdapter().get_events_snapshot(
            symbol="002371.SZ", as_of_date=date(2026, 9, 24)
        )
