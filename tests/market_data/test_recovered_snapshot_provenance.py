from __future__ import annotations

from copy import deepcopy
from datetime import UTC, datetime
from pathlib import Path

import pytest

from research_system.market_data.contracts import (
    EvidenceGrade,
    EvidenceInput,
    SnapshotIngestInput,
    SnapshotStatus,
    canonical_hash,
    canonical_json,
)
from research_system.market_data.models import MarketDataEvidence
from research_system.market_data.recovery_evidence import (
    RecoverySource,
    parse_postfetch_observations,
)
from research_system.market_data.research_archive import ResearchDocumentStore

STAMP = datetime(2026, 11, 12, 8, tzinfo=UTC)


@pytest.fixture
def ingest() -> SnapshotIngestInput:
    return SnapshotIngestInput(
        symbol="600000.SH",
        market="CN_EQUITY",
        dimension="2_kline",
        exchange_timezone="Asia/Shanghai",
        as_of_date=STAMP.date(),
        status=SnapshotStatus.AVAILABLE,
        payload={
            "ohlcv": [{"close": 4}],
            "corporate_actions": [{"provider": "current"}],
        },
        query_manifest={
            "agent_recovery": {"job_id": "job"},
            "coverage": {"ohlcv_adjustment": "qfq", "days": 10},
            "field_queries": {"corporate_actions": {"provider": "current"}},
        },
        field_sources={"close": "current"},
        published_at=STAMP,
        observed_at=STAMP,
        effective_at=STAMP,
        ingested_at=STAMP,
    )


@pytest.mark.parametrize(
    ("original", "close"), [("raw", 10), ("none", 10), ("unadjusted", 10), ("qfq", 4)]
)
def test_price_proof_keeps_raw_history_and_new_disclosures(
    ingest: SnapshotIngestInput, original: str, close: int
) -> None:
    source = RecoverySource(
        "id",
        "hash",
        {
            "_uzi_raw_result": {"data": {"raw": [1]}},
            "ohlcv": [{"close": 10}],
            "corporate_actions": [{"provider": "old"}],
            "adjustment_factors": [1],
        },
        {
            "coverage": {"ohlcv_adjustment": original},
            "price_evidence": {"source": "price"},
            "field_queries": {
                "corporate_actions": {"provider": "old"},
                "adjustment_factors": {"provider": "original"},
            },
        },
        {"close": "old", "open": "old"},
    )
    before = deepcopy(source)
    source.preserve_source(ingest)
    assert ingest.payload["ohlcv"][0]["close"] == close
    assert ingest.query_manifest["coverage"] == {
        "ohlcv_adjustment": original,
        "days": 10,
    }
    assert ingest.payload["corporate_actions"] == [{"provider": "current"}]
    assert ingest.query_manifest["field_queries"] == {
        "corporate_actions": {"provider": "current"},
        "adjustment_factors": {"provider": "original"},
    }
    assert ingest.field_sources == {"close": "current", "open": "old"}
    assert ingest.query_manifest["price_evidence"] == {"source": "price"}
    ingest.payload["_uzi_collector_original_result"]["data"]["raw"].append(2)
    ingest.payload["adjustment_factors"].append(2)
    assert source == before


@pytest.mark.parametrize("changed", [False, True])
def test_transport_proof_only_applies_to_unchanged_roots(
    ingest: SnapshotIngestInput, changed: bool
) -> None:
    transport = {"_uzi_root_fields": {"price": 1}}
    source = RecoverySource(
        "id", "hash", transport, {"native_symbol_transport": {"version": "fixed"}}, {}
    )
    row = MarketDataEvidence(
        provider="old",
        source_kind="native_symbol_transport",
        content_hash="a" * 64,
        published_at=STAMP,
        observed_at=STAMP,
        grade="A",
        immutable_proof=True,
        is_manual=False,
        metadata_json={},
    )
    ingest.evidence.append(
        EvidenceInput(
            provider="current",
            source_kind="native_symbol_transport",
            content_hash="b" * 64,
            published_at=STAMP,
            observed_at=STAMP,
            grade=EvidenceGrade.A,
            immutable_proof=True,
        )
    )
    source.preserve_evidence(
        ingest, {} if changed else transport, transport, [row, row]
    )
    assert [item.provider for item in ingest.evidence] == (
        ["current"] if changed else ["old"]
    )
    assert ("native_symbol_transport" in ingest.query_manifest) is not changed
    assert ("_uzi_root_fields" in ingest.payload) is not changed


def test_postfetch_keeps_only_receipt_in_manifest(
    ingest: SnapshotIngestInput, tmp_path: Path
) -> None:
    response = {"articles": [{"title": "example"}]}
    observation = {
        "response": response,
        "source_id": "official",
        "observed_at": STAMP.isoformat(),
        "request": {"url": "https://example.invalid/"},
    }
    recovery = {
        "facts": {
            "_uzi_postfetch": {
                "version": "v1",
                "observations": [observation, {"status": "failed"}],
                "search_budget": {"used": 1},
            }
        }
    }
    before = deepcopy(recovery)
    parse_postfetch_observations(
        recovery, ingest, "2_kline", ResearchDocumentStore(tmp_path)
    )
    manifest = ingest.query_manifest["native_postfetch"]
    receipt, failed = manifest["observations"]
    assert "response" not in receipt
    assert (
        Path(receipt["content_ref"]).read_bytes() == canonical_json(response).encode()
    )
    assert (
        receipt["content_hash"]
        == canonical_hash(response)
        == ingest.evidence[0].content_hash
    )
    assert ingest.evidence[0].grade == EvidenceGrade.C
    assert failed == {"status": "failed"}
    assert manifest["search_budget"] == {"used": 1}
    assert recovery == before
