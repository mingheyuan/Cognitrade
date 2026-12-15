from __future__ import annotations

from datetime import UTC, datetime, timedelta
from hashlib import sha256

import pytest

from research_system.market_data.publication_dates import parse_publication_proof

CUTOFF = datetime(2026, 11, 12, 8, tzinfo=UTC)
LOWER = CUTOFF - timedelta(days=365)


def test_nested_metadata_preserves_hash_and_distinguishes_capture_from_publication() -> (
    None
):
    content = b'<script type="application/ld+json">{"@graph":[{"datePublished":"2026-11-12T14:00:00+08:00","dateModified":"2026-11-12T15:00:00+08:00"}]}</script>'
    result = parse_publication_proof(content, lower=LOWER, cutoff=CUTOFF)
    assert result == {
        "published_at": "2026-11-12T06:00:00+00:00",
        "modified_at": "2026-11-12T07:00:00+00:00",
        "publication_basis": "publisher_page_metadata",
        "publisher_page_hash": sha256(content).hexdigest(),
        "historical_search_index_replayed": False,
        "historical_summary_version_proven": False,
    }


def test_broken_script_does_not_erase_independent_meta_tag(
    caplog: pytest.LogCaptureFixture,
) -> None:
    content = b'<meta name="pubdate" content="2026-11-11"><script type="application/ld+json">sensitive</script>'
    result = parse_publication_proof(content, lower=LOWER, cutoff=CUTOFF)
    assert result["published_at"].startswith("2026-11-11")
    assert result["modified_at"] is None
    assert "macro.publication_jsonld failed type=JSONDecodeError" in caplog.text
    assert "sensitive" not in caplog.text


@pytest.mark.parametrize(
    ("content", "reason"),
    [
        (b'<meta name="pubdate" content="2026-11-12">', "source_after_cutoff"),
        (
            b'<meta name="pubdate" content="2026-11-10"><meta name="dateModified" content="2026-11-13">',
            "source_after_cutoff",
        ),
        (b'<meta name="pubdate" content="2025-10-01">', "source_outside_window"),
        (b"<title>2026-11-10</title>", "source_publication_unknown"),
    ],
)
def test_publisher_dates_are_required_and_bounded(content: bytes, reason: str) -> None:
    with pytest.raises(ValueError, match=f"^{reason}$"):
        parse_publication_proof(content, lower=LOWER, cutoff=CUTOFF)


def test_publisher_label_supplies_time_when_metadata_is_absent() -> None:
    content = '<meta charset="utf-8"><p>发布时间：2026/11/12 15:30</p>'.encode()
    assert (
        parse_publication_proof(content, lower=LOWER, cutoff=CUTOFF)["published_at"]
        == "2026-11-12T07:30:00+00:00"
    )
