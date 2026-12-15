"""Full text must match the immutable evidence and snapshot, including UTF-8 lengths."""

from hashlib import sha256
from pathlib import Path

import pytest

from research_system.market_data.models import MarketDataEvidence, MarketDataSnapshot
from research_system.market_data.research_archive import ResearchDocumentStore
from research_system.market_data.research_archive_text import (
    INLINE_TEXT_BYTES,
    ResearchTextError,
    archive_text,
    snapshot_text_bindings,
    text_binding_identity,
    verified_text_projection,
)


def test_bound_text_survives_a_split_utf8_excerpt(tmp_path: Path) -> None:
    source = sha256(b"html").hexdigest()
    text = "x" * (INLINE_TEXT_BYTES - 1) + "中国经济"
    excerpt, binding = archive_text(
        ResearchDocumentStore(tmp_path),
        text,
        source_hash=source,
        extraction={"extractor": "beautifulsoup"},
    )
    proof = MarketDataEvidence(
        evidence_key="report",
        content_hash=source,
        metadata_json={"text_extraction": binding},
    )
    snapshot = MarketDataSnapshot(
        query_manifest_json={
            "research_archive": {
                "text_extractions": [{"evidence_key": "report", "binding": binding}]
            }
        }
    )
    assert excerpt == "x" * (INLINE_TEXT_BYTES - 1)
    assert binding["inline_truncated"] is True
    assert binding["inline_utf8_bytes"] == len(excerpt)
    expected = snapshot_text_bindings(snapshot, [proof])["report"]
    view = verified_text_projection(proof, expected)
    assert view["content"] == text
    assert view["text_extraction"] == binding
    assert view["text_extraction"] is not binding
    identity = text_binding_identity(proof.metadata_json)
    assert identity == {k: v for k, v in binding.items() if k != "text_content_ref"}


@pytest.mark.parametrize(
    "replacement,code",
    [
        (b"report", "archive_text_hash_mismatch"),
        (b"body", "archive_text_length_mismatch"),
        (None, "archive_text_unavailable"),
    ],
)
def test_missing_or_replaced_file_cannot_satisfy_binding(
    tmp_path: Path, replacement: bytes | None, code: str
) -> None:
    source = sha256(b"pdf").hexdigest()
    _, binding = archive_text(
        ResearchDocumentStore(tmp_path),
        "报告",
        source_hash=source,
        extraction={"extractor": "pypdf"},
    )
    proof = MarketDataEvidence(
        content_hash=source, metadata_json={"text_extraction": binding}
    )
    location = Path(str(binding["text_content_ref"]))
    if replacement is None:
        location.unlink()
    else:
        location.write_bytes(replacement)
    with pytest.raises(ResearchTextError) as error:
        verified_text_projection(proof, binding)
    assert error.value.code == code


def test_legacy_snapshot_cannot_discover_text_from_evidence_alone() -> None:
    proof = MarketDataEvidence(
        evidence_key="legacy", metadata_json={"text_extraction": {"version": "old"}}
    )
    snapshot = MarketDataSnapshot(query_manifest_json={})
    assert snapshot_text_bindings(snapshot, [proof]) == {}
