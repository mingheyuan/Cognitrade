from __future__ import annotations

from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import patch

from domain_packs.finance_ashare.subagents.uzi_qualitative_deep_dive import (
    DEFAULT_PROMPT_VIEW_MAX_CHARACTERS,
)
from research_system.market_data import research_enrichment as enrichment


def _doc(idx: int, body_len: int, *, published_at: str = "2026-11-05T00:00:00+00:00"):
    body = f"DOC_{idx}_START_" + ("半导体行业披露事实。" * ((body_len // 9) + 1))
    body = body[: body_len - len(f"_DOC_{idx}_END")] + f"_DOC_{idx}_END"
    return {
        "evidence_id": f"ev-{idx}",
        "document_hash": f"h-{idx}".ljust(64, "0"),
        "text_content_hash": f"th-{idx}".ljust(64, "0"),
        "url": f"https://www.cninfo.com.cn/doc/{idx}.pdf",
        "title": f"公告 {idx}",
        "published_at": published_at,
        "observed_at": "2026-11-06T00:00:00+00:00",
        "retrieved_at": "2026-11-06",
        "inline_content": body,
    }


def _fake_group_result(dimensions, urls_by_dim=None):
    urls_by_dim = urls_by_dim or {}
    return {
        "research": {
            "agent_reviewed": True,
            "group_label": "B · Industry-Events",
            "dimensions": [
                {
                    "dimension_id": dim,
                    "evidence": [
                        {
                            "source": "official",
                            "url": urls_by_dim[dim],
                            "retrieved_at": "2026-11-06",
                            "finding": f"{dim} 行业披露事实一：产能扩张稳定。",
                        },
                        {
                            "source": "official",
                            "url": urls_by_dim[dim],
                            "retrieved_at": "2026-11-06",
                            "finding": f"{dim} 行业披露事实二：订单需求明确。",
                        },
                    ]
                    if urls_by_dim.get(dim)
                    else [
                        {"source": "unknown", "finding": f"{dim} 缺少原文披露一，无法核验具体数据。"},
                        {"source": "unknown", "finding": f"{dim} 缺少原文披露二，保持缺失标注不变。"},
                    ],
                    "associations": [],
                    "conclusion": "仅依据已提供原文完成合规结论摘要。",
                }
                for dim in dimensions
            ],
        },
        "proposals": [],
    }


def test_request_fact_proposals_under_budget_is_noop():
    dims = ("7_industry", "15_events")
    inputs = {
        "7_industry": {
            "snapshot_id": "s1",
            "snapshot_hash": "a" * 64,
            "allowed_urls": ["https://www.cninfo.com.cn/doc/0.pdf"],
            "documents": [_doc(0, 500)],
        },
        "15_events": {
            "snapshot_id": "s2",
            "snapshot_hash": "b" * 64,
            "allowed_urls": [],
            "documents": [],
        },
    }
    captured = {}

    def _mock_parse(provider, *, schema, system_prompt, user_prompt, **kwargs):
        captured["total_len"] = len(system_prompt) + len(user_prompt)
        captured["user_prompt"] = user_prompt
        return schema.model_validate(
            _fake_group_result(dims, {"7_industry": "https://www.cninfo.com.cn/doc/0.pdf"})
        )

    with patch.object(enrichment, "parse_uzi_structured", side_effect=_mock_parse):
        out = enrichment.request_fact_proposals(
            SimpleNamespace(available=True),
            group_label="B · Industry-Events",
            dimensions=dims,
            inputs=inputs,
            deadline_at=9e9,
        )
    assert out["status"] == "completed", out
    assert "deferred_document_ids" not in out
    assert captured["total_len"] <= DEFAULT_PROMPT_VIEW_MAX_CHARACTERS
    assert "DOC_0_START_" in captured["user_prompt"]
    assert "_DOC_0_END" in captured["user_prompt"]


def test_request_fact_proposals_over_budget_admits_whole_docs_and_marks_degraded():
    dims = ("7_industry", "15_events")
    # Create 4 documents of 160,000 chars each (~640k > 500k budget)
    docs_7 = [
        _doc(0, 160_000, published_at="2026-11-08T00:00:00+00:00"),
        _doc(1, 160_000, published_at="2026-11-02T00:00:00+00:00"),
    ]
    docs_15 = [
        _doc(2, 160_000, published_at="2026-11-07T00:00:00+00:00"),
        _doc(3, 160_000, published_at="2026-11-01T00:00:00+00:00"),
    ]
    inputs = {
        "7_industry": {
            "snapshot_id": "s1",
            "snapshot_hash": "a" * 64,
            "allowed_urls": [d["url"] for d in docs_7],
            "documents": docs_7,
        },
        "15_events": {
            "snapshot_id": "s2",
            "snapshot_hash": "b" * 64,
            "allowed_urls": [d["url"] for d in docs_15],
            "documents": docs_15,
        },
    }
    captured = {}

    def _mock_parse(provider, *, schema, system_prompt, user_prompt, **kwargs):
        captured["total_len"] = len(system_prompt) + len(user_prompt)
        captured["user_prompt"] = user_prompt
        return schema.model_validate(
            _fake_group_result(
                dims,
                {"7_industry": docs_7[0]["url"], "15_events": docs_15[0]["url"]},
            )
        )

    with patch.object(enrichment, "parse_uzi_structured", side_effect=_mock_parse):
        out = enrichment.request_fact_proposals(
            SimpleNamespace(available=True),
            group_label="B · Industry-Events",
            dimensions=dims,
            inputs=inputs,
            deadline_at=9e9,
        )

    assert captured["total_len"] <= DEFAULT_PROMPT_VIEW_MAX_CHARACTERS
    assert out["status"] == "degraded"
    assert out["budget_degrade_reason"] == "whole_document_budget_deferred"
    assert set(out["deferred_document_ids"]) == {"ev-1", "ev-3"}
    assert len(inputs["7_industry"]["documents"]) == 2
    # Admitted docs must be WHOLE (both start and end markers intact), never sliced!
    for admitted_idx in (0, 2):
        assert f"DOC_{admitted_idx}_START_" in captured["user_prompt"]
        assert f"_DOC_{admitted_idx}_END" in captured["user_prompt"]
    for deferred_idx in (1, 3):
        assert f"DOC_{deferred_idx}_START_" not in captured["user_prompt"]
