from __future__ import annotations

from collections.abc import Mapping
from datetime import date
from pathlib import Path
from typing import Any
from unittest.mock import Mock

import pytest

from research_system.adapters.vendors import unified_web_search
from research_system.adapters.vendors.uzi_policy_search import (
    FIELDS,
    collect_policy_search,
)

DAY = date(2026, 11, 12)
URL = "https://www.gov.cn/sample"


def page(published: str) -> Mock:
    result = Mock(status_code=200)
    result.iter_content.return_value = [
        f'<meta name="pubdate" content="{published}">'.encode()
    ]
    return result


@pytest.mark.parametrize(
    ("published", "accepted"), [("2026-11-10", True), ("2026-11-13", False)]
)
def test_repeated_candidate_uses_same_dated_evidence(
    tmp_path: Path, published: str, accepted: bool
) -> None:
    client = Mock()
    response = page(published)
    client.get.return_value = response
    search = Mock(
        return_value=[
            {"url": URL, "title": "title", "body": "鼓励、支持"},
            {"url": URL + "/empty", "body": " "},
            {"url": "https://example.invalid", "body": "unsupported"},
        ]
    )
    result: Mapping[str, Any] = collect_policy_search(
        industry="机械",
        as_of_date=DAY,
        workspace_root=tmp_path,
        search=search,
        http=client,
    )
    assert search.call_count == 4
    client.get.assert_called_once()
    response.close.assert_called_once()
    client.close.assert_not_called()
    for key in FIELDS:
        row = result["data"]["policy_search_coverage"][key]
        assert row["accepted_count"] == int(accepted)
        assert row["result_count"] == 3
        expected = ["empty_summary", "source_outside_native_scope"]
        if not accepted:
            expected.insert(0, "source_after_cutoff")
        assert [r["reason"] for r in row["rejections"]] == expected


def test_additional_provider_merges_unique_urls_in_first_seen_order(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    first = {"url": URL, "body": "支持、鼓励"}
    second = {"url": URL + "/second", "body": "补贴"}
    configured = Mock(return_value=[("tavily", "one"), ("exa", "two")])
    read = Mock(
        side_effect=[
            {"status": "ok", "provider": "tavily", "results": [first]},
            {"status": "ok", "provider": "exa", "results": [first, second, second]},
        ]
        * 4
    )
    monkeypatch.setattr(
        unified_web_search, "configured_compliant_providers", configured
    )
    monkeypatch.setattr(unified_web_search, "unified_search", read)
    client = Mock()
    client.get.side_effect = lambda *a, **kw: page("2026-11-10")
    result: Mapping[str, Any] = collect_policy_search(
        industry="机械", as_of_date=DAY, workspace_root=tmp_path, http=client
    )
    assert [c.kwargs.get("prefer_provider") for c in read.call_args_list] == [
        None,
        "exa",
    ] * 4
    assert [c.args[0] for c in client.get.call_args_list] == [URL, URL + "/second"]
    for call in read.call_args_list:
        assert call.kwargs["allow_ddgs_fallback"] is False
        assert call.kwargs["start_date"] == "2025-11-12"
        assert call.kwargs["end_date"] == "2026-11-13"
    for key in FIELDS:
        rows = result["data"]["policy_search_inputs"][key]
        assert [row["url"] for row in rows] == [URL, URL + "/second"]


def test_only_owned_session_is_closed_on_source_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    session = Mock()
    monkeypatch.setattr("requests.Session", Mock(return_value=session))
    search = Mock(side_effect=TimeoutError("private details"))
    result: Mapping[str, Any] = collect_policy_search(
        industry="机械", as_of_date=DAY, workspace_root=tmp_path, search=search
    )
    session.close.assert_called_once()
    session.get.assert_not_called()
    assert "private details" not in repr(result)
    assert [item["status"] for item in result["_source_trace"]] == [
        "provider_unavailable"
    ] * 4
