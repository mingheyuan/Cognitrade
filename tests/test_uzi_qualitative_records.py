"""Offline archive projections retain document ownership and the full frozen text."""

from copy import deepcopy
from hashlib import sha256

from domain_packs.finance_ashare.subagents.uzi_qualitative_deep_dive import (
    build_dimension_context,
    fixed_report_inputs,
)


def archive_row(key: str, body: str, url: str) -> dict[str, object]:
    digest = sha256(body.encode()).hexdigest()
    return {
        "symbol": "600519.SH",
        "snapshot_type": "macro",
        "dimension": "3_macro",
        "snapshot_id": key,
        "snapshot_date": "2026-11-05",
        "query_manifest": {"pit_mode": "historical_reconstruction"},
        "source_refs": [
            {
                "type": "market_data_evidence",
                "source_kind": "research_document",
                "url": url,
                "content": body,
                "title": "source",
                "content_hash": digest,
                "content_ref": f"documents/{digest}.pdf",
                "id": f"{key}-ref",
                "evidence_mode": "contemporaneous_archive",
            },
        ],
    }


def test_shared_text_keeps_every_owner_in_source_order() -> None:
    url = "https://offline.example/archive"
    rows = [archive_row(key, "sample", url) for key in ("b", "a", "b")]
    original = deepcopy(rows)
    _, _, docs = fixed_report_inputs(rows, {})
    assert len(docs) == 1
    assert [owner["snapshot_id"] for owner in docs[0]["archive_bindings"]] == ["b", "a"]
    assert rows == original


def test_dimension_excerpt_and_shared_text_have_separate_lengths() -> None:
    body = "观测" * 1500
    row = archive_row("record", body, "https://offline.example/archive")
    projected, _, docs = fixed_report_inputs([row], {})
    evidence = build_dimension_context(projected, "3_macro", stock_documents=docs)
    assert docs[0]["finding"] == body
    assert docs[0]["full_document_reading_claimed"] is False
    assert evidence["evidence_records"][0]["finding"] == body[:2000]
    assert evidence["allowed_urls"] == ["https://offline.example/archive"]


def test_normalized_url_preserves_original_binding_and_rejects_unscoped_documents() -> (
    None
):
    url = "https://offline.example/url,"
    row = archive_row("a", "sample", url)
    unscoped = archive_row("other", "other", "https://offline.example/other")
    unscoped.pop("symbol")
    projected, _, docs = fixed_report_inputs([row, unscoped], {})
    assert len(docs) == 1
    assert docs[0]["url"] == url[:-1]
    assert docs[0]["archive_bindings"][0]["url"] == url
    assert build_dimension_context(projected, "3_macro")["allowed_urls"] == [
        url[:-1],
        "https://offline.example/other",
    ]


def test_native_equality_does_not_merge_boolean_and_integer() -> None:
    row = archive_row("a", "sample", "https://offline.example/a")
    row["facts"] = {"x": True, "y": 2, "_uzi_raw_result": {"data": {"x": 1, "y": 2}}}
    projected, _, _ = fixed_report_inputs([row], {})
    assert projected[0]["facts"] == {
        "x": True,
        "_uzi_raw_result": {"data": {"x": 1, "y": 2}},
    }
    assert projected[0]["materialized_transport_view"] == {
        "version": "materialized-research-transport-v2",
        "native_data_field_refs": {"y": ["_uzi_raw_result", "data", "y"]},
    }
