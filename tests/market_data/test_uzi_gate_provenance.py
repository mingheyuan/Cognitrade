"""UZI quality, independent price proofs and symbol-level observations."""

from copy import deepcopy
from datetime import date

import pytest
from pydantic import ValidationError

from research_system.market_data.contracts import (
    EvidenceGrade,
    SnapshotIngestInput,
    SnapshotStatus,
    canonical_hash,
    cutoff_at_for_date,
)
from research_system.market_data.uzi_adapter import UziSnapshotAdapter

_TODAY = date(2026, 8, 20)
_PRIOR = date(2026, 8, 19)
_ZONE = "Asia/Shanghai"
_SYMBOL = "600519.SH"


def _ingest(dimension: str, day: date, **values: object) -> SnapshotIngestInput:
    adapter = UziSnapshotAdapter()
    snapshot = {
        "snapshot_type": adapter.registry.get(dimension).snapshot_type,
        "retrieved_at": "2026-08-20T10:00:00+08:00",
        "quality_status": "full",
        **values,
    }
    original = deepcopy(snapshot)
    result = adapter.adapt(
        snapshot,
        symbol=_SYMBOL,
        market="cn_equity",
        exchange_timezone=_ZONE,
        as_of_date=day,
        collection_task_id="task",
        provider_attempt_id="attempt",
    )
    assert snapshot == original
    assert result.collection_task_id == "task"
    assert result.provider_attempt_id == "attempt"
    return result


@pytest.mark.parametrize(
    ("pipeline", "expected", "available"),
    [
        ({"error": "quota"}, "error", False),
        ({"quality": "error"}, "error", False),
        ({"error": "quota", "quality": "partial"}, "partial", True),
    ],
)
def test_pipeline_failure_and_partial_data(
    pipeline: dict[str, str], expected: str, available: bool
) -> None:
    raw = {"code": _SYMBOL, "industry": "食品", "price": 51}
    row = _ingest(
        "0_basic",
        _TODAY,
        facts={"_uzi_raw_result": {"data": raw, "_pipeline": pipeline}},
    )
    assert row.validation["native_available"] is available
    assert row.validation["native_quality_status"] == expected
    assert row.query_manifest["native_quality_status"] == expected
    assert row.status == (
        SnapshotStatus.AVAILABLE if available else SnapshotStatus.DATA_GAP
    )
    assert row.validation["audit_passed"] is False


@pytest.mark.parametrize(
    ("day", "status"),
    [(_PRIOR, "not_fixed_historical"), (_TODAY, "fixed_observation")],
)
def test_symbol_transport_has_its_own_cutoff(day: date, status: str) -> None:
    transport = {
        "_uzi_top_level_fields": {"bonus": 0},
        "_uzi_root_fields": {"ticker": _SYMBOL},
    }
    stamp = {"safe": True, "requested_as_of_date": day.isoformat()}
    row = _ingest(
        "0_basic",
        day,
        facts={"code": _SYMBOL, "name": "样本", **transport},
        historical_reconstruction=stamp if day == _PRIOR else None,
    )
    assert row.validation["pit_safe"] is True
    assert row.published_at == (
        cutoff_at_for_date(day, _ZONE) if day == _PRIOR else row.observed_at
    )
    manifest = row.query_manifest["native_symbol_transport"]
    assert manifest["bonus_status"] == status
    assert manifest["content_hash"] == canonical_hash(transport)
    hashes = [
        e.content_hash
        for e in row.evidence
        if e.source_kind == "native_symbol_transport"
    ]
    assert hashes == ([canonical_hash(transport)] if day == _TODAY else [])
    assert row.payload["_uzi_top_level_fields"] == {"bonus": 0}


def test_reconstruction_cannot_predate_the_closing_cutoff() -> None:
    with pytest.raises(
        ValidationError, match="evidence cannot be observed before it is published"
    ):
        _ingest(
            "0_basic",
            _TODAY,
            facts={"code": _SYMBOL, "name": "样本"},
            historical_reconstruction={
                "safe": True,
                "requested_as_of_date": _TODAY.isoformat(),
            },
        )


def test_replay_actions_preserve_native_lineage_and_explicit_bar_bindings() -> None:
    data = {"corporate_actions": [{"ratio": 2}], "ohlcv": [{"close": 11}]}
    row = _ingest(
        "2_kline",
        _TODAY,
        field_sources={"raw.ohlcv.*.close": "bars"},
        facts={
            "_uzi_raw_result": {
                "data": data,
                "field_sources": {
                    "corporate_actions": "native",
                    "ohlcv.*.close": "adjusted",
                },
            },
            "price_evidence": {
                "status": "available",
                "corporate_actions": [],
                "field_sources": {"corporate_actions": "independent"},
            },
        },
    )
    assert row.payload["_uzi_raw_result"]["data"] == data
    assert row.payload["raw"]["corporate_actions"] == []
    assert row.field_sources["raw.ohlcv.*.close"] == "bars"
    assert row.field_sources["_uzi_raw_result.data.ohlcv.*.close"] == "adjusted"
    assert row.field_sources["raw.corporate_actions"] == "independent"
    assert row.field_sources["_uzi_raw_result.data.corporate_actions"] == "native"


def test_unavailable_disclosure_binds_reason_and_date() -> None:
    row = UziSnapshotAdapter().disclosed_gap(
        symbol=_SYMBOL,
        market="cn_equity",
        exchange_timezone=_ZONE,
        dimension="0_basic",
        as_of_date=_PRIOR,
        reason_code="unavailable",
        message="历史记录缺失",
        attempted_reconstruction=True,
    )
    assert row.status == SnapshotStatus.DATA_GAP
    assert row.effective_at == cutoff_at_for_date(_PRIOR, _ZONE)
    assert row.query_manifest["degradation"]["attempted_reconstruction"] is True
    assert row.payload["excluded_from_scoring"] is True
    (proof,) = row.evidence
    assert proof.grade == EvidenceGrade.C
    assert proof.immutable_proof is False
    assert proof.published_at == proof.observed_at == row.observed_at
    assert proof.content_hash == canonical_hash(
        {
            "symbol": _SYMBOL,
            "dimension": "0_basic",
            "as_of_date": _PRIOR,
            "reason_code": "unavailable",
        }
    )
