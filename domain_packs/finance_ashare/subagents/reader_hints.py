"""Bound the three independent prompt sections for a frozen research session."""

from __future__ import annotations

import json
from collections.abc import Mapping, Sequence
from typing import TypedDict

from domain_packs.finance_ashare import prompt_templates as prompts


class CatalogEntry(TypedDict):
    id: str
    characters: int
    labels: list[str]


def _primary_label(doc: CatalogEntry) -> str:
    # FrozenDocuments retains all labels of a deduplicated body in sorted order.
    labels = doc["labels"]
    return next((label for label in labels if label), labels[0])


def catalog_priority(doc: CatalogEntry) -> tuple[int, str, str]:
    primary = _primary_label(doc)
    if primary.startswith("company_context"):
        rank = 0
    elif primary.startswith("evidence."):
        rank = 1
    elif primary.startswith("stock_document["):
        rank = 2
    else:
        rank = 3
    return rank, primary, doc["id"]


def _encode_section(value: object) -> str:
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"))


def encode_catalog(catalog: Sequence[CatalogEntry], limit: int) -> str:
    rows: list[dict[str, str | int]] = []
    for index, doc in enumerate(catalog):
        entry: dict[str, str | int] = {
            "id": doc["id"],
            "chars": doc["characters"],
            "label": _primary_label(doc)[:80],
        }
        if len(_encode_section([*rows, entry])) > limit:
            rows.append({"truncated": len(catalog) - index})
            break
        rows.append(entry)
    return _encode_section(rows)


def encode_allowed_urls(urls_by_dimension: Mapping[str, list[str]], limit: int) -> str:
    selected: dict[str, list[str]] = {}
    for dimension, urls in urls_by_dimension.items():
        if not urls:
            continue
        candidate = {**selected, dimension: urls[:25]}
        if len(_encode_section(candidate)) > limit:
            # Only the first overflowing dimension can use the shorter list.
            candidate[dimension] = urls[:5]
            if len(_encode_section(candidate)) <= limit:
                selected = candidate
            break
        selected = candidate
    return _encode_section(selected)


def inline_documents(
    catalog: Sequence[CatalogEntry], bodies: Mapping[str, str], limit: int
) -> str:
    rows: list[dict[str, str]] = []
    for doc in catalog:
        label = _primary_label(doc)
        if not label.startswith(("company_context", "evidence.")):
            continue
        body = bodies[doc["id"]]
        if len(body) > 2500:
            continue
        entry = {"id": doc["id"], "label": label[:80], "text": body}
        if len(_encode_section([*rows, entry])) > limit:
            break
        rows.append(entry)
    if not rows:
        return ""
    return prompts.TEMPLATES["inline_docs"].format(documents=_encode_section(rows))
