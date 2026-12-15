"""Publication and modification evidence for date-bounded search results."""

from __future__ import annotations

import json
import re
from collections.abc import Iterable
from datetime import datetime
from hashlib import sha256
from typing import Protocol, TypedDict

from research_system.runtime.event_store import record_runtime_failure


class PublicationResponse(Protocol):
    status_code: int

    def raise_for_status(self) -> None: ...
    def iter_content(self, *, chunk_size: int) -> Iterable[bytes]: ...
    def close(self) -> None: ...


class PublicationClient(Protocol):
    def get(
        self,
        url: str,
        *,
        timeout: tuple[float, float],
        stream: bool,
        allow_redirects: bool,
    ) -> PublicationResponse: ...


class Cancellation(Protocol):
    def is_set(self) -> bool: ...


class PublicationProof(TypedDict):
    published_at: str
    modified_at: str | None
    publication_basis: str
    publisher_page_hash: str
    historical_search_index_replayed: bool
    historical_summary_version_proven: bool


def _parse_structured_dates(metadata: dict[str, str], script: str) -> None:
    try:
        payload = json.loads(script)
    except (ValueError, TypeError) as exc:
        # A broken structured block does not invalidate independent publisher tags.
        record_runtime_failure("macro.publication_jsonld", exc)
    else:
        pending = [payload]
        while pending:
            value = pending.pop()
            if isinstance(value, dict):
                for key in ("datePublished", "dateModified"):
                    if isinstance(value.get(key), str):
                        metadata.setdefault(key.lower(), value[key])
                pending.extend(
                    item for item in value.values() if isinstance(item, (dict, list))
                )
            elif isinstance(value, list):
                pending.extend(value)


def parse_publication_proof(
    content: bytes, *, cutoff: datetime, lower: datetime
) -> PublicationProof:
    from bs4 import BeautifulSoup

    from research_system.market_data.research_archive import parse_publication_time

    soup = BeautifulSoup(content, "html.parser")
    metadata = {
        str(row.get("name") or row.get("property") or "").lower(): str(
            row.get("content") or ""
        )
        for row in soup.find_all("meta")
    }
    for script in soup.find_all("script", type="application/ld+json"):
        _parse_structured_dates(metadata, script.string or script.get_text())

    def stamp(keys: tuple[str, ...]) -> datetime | None:
        return next(
            (
                parsed
                for key in keys
                if (parsed := parse_publication_time(metadata.get(key)))
            ),
            None,
        )

    published = stamp(
        (
            "article:published_time",
            "pubdate",
            "publishdate",
            "publication_date",
            "firstpublishedtime",
            "datepublished",
            "publish_time",
            "date",
            "createdate",
        )
    )
    if published is None:
        match = re.search(
            r"(?:发布时间|发布日期|发表时间|更新时间)\s*[:：]?\s*(\d{4}[-/]\d{1,2}[-/]\d{1,2}(?:\s+\d{1,2}:\d{2}(?::\d{2})?)?)",
            soup.get_text(" ", strip=True),
        )
        published = (
            parse_publication_time(match.group(1).replace("/", "-")) if match else None
        )
    modified = stamp(
        (
            "article:modified_time",
            "lastmodifiedtime",
            "last-modified",
            "modified_date",
            "datemodified",
        )
    )
    if published is None:
        raise ValueError("source_publication_unknown")
    if published > cutoff or (modified is not None and modified > cutoff):
        raise ValueError("source_after_cutoff")
    if published < lower:
        raise ValueError("source_outside_window")
    return {
        "published_at": published.isoformat(),
        "modified_at": modified.isoformat() if modified else None,
        "publication_basis": "publisher_page_metadata",
        "publisher_page_hash": sha256(content).hexdigest(),
        "historical_search_index_replayed": False,
        "historical_summary_version_proven": False,
    }
