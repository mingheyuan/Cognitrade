"""Pinned presentation limits for evidence available to the frozen reader."""

import json

from domain_packs.finance_ashare.subagents.reader_hints import (
    CatalogEntry,
    catalog_priority,
    encode_allowed_urls,
    encode_catalog,
    inline_documents,
)


def test_catalog_orders_labels_and_reports_first_overflow() -> None:
    entries: list[CatalogEntry] = [
        {"id": "p", "labels": ["stock_document[0].年报"], "characters": 5},
        {"id": "a", "labels": ["snapshot[0].price"], "characters": 6},
        {"id": "v", "labels": ["evidence.macro"], "characters": 10},
        {"id": "c", "labels": ["company_context"], "characters": 7},
    ]
    ranked = sorted(entries, key=catalog_priority)
    assert [doc["id"] for doc in ranked] == ["c", "v", "p", "a"]
    first = encode_catalog(ranked[:1], 100)
    assert json.loads(encode_catalog(ranked, len(first))) == [
        {"id": "c", "chars": 7, "label": "company_context"},
        {"truncated": 3},
    ]


def test_urls_try_only_five_links_at_the_first_overflow() -> None:
    links = [f"https://example.test/{index}" for index in range(30)]
    bundle = {"macro": [], "industry": links, "policy": links[:1]}
    assert json.loads(encode_allowed_urls(bundle, 4000)) == {
        "industry": links[:25],
        "policy": links[:1],
    }
    limit = len(encode_allowed_urls({"industry": links[:5]}, 4000))
    assert json.loads(encode_allowed_urls(bundle, limit)) == {"industry": links[:5]}
    assert encode_allowed_urls(bundle, limit - 1) == "{}"


def test_only_short_evidence_bodies_fit_the_inline_section() -> None:
    catalog: list[CatalogEntry] = [
        {"id": "a", "labels": ["company_context"], "characters": 2501},
        {"id": "b", "labels": ["evidence.主体"], "characters": 2500},
        {"id": "c", "labels": ["snapshot[0]"], "characters": 1},
    ]
    bodies = {"a": "文" * 2501, "b": "研" * 2500, "c": "价"}
    section = inline_documents(catalog, bodies, 3200)
    assert json.loads(section.split("=", 1)[1]) == [
        {"id": "b", "label": "evidence.主体", "text": bodies["b"]}
    ]
    assert inline_documents(catalog, bodies, 1000) == ""
