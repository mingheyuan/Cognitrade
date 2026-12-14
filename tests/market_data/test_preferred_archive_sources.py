from copy import deepcopy
from datetime import date
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from research_system.market_data.contracts import canonical_hash
from research_system.market_data.dimension_contracts import DEFAULT_DIMENSION_REGISTRY
from research_system.market_data.preferred_archive_sources import (
    acquire_preferred_archive_source, expected_native_result, merge_preferred_archive_ingest,
)
from research_system.market_data.uzi_adapter import UziSnapshotAdapter


AS_OF = date(2026, 9, 24)


def setup(dimension="14_moat"):
    task = SimpleNamespace(dimension=dimension, symbol="002371.SZ", market="CN_EQUITY",
                           exchange_timezone="Asia/Shanghai", id="01M41HEZHTBWF57WEDMRRNB9K6", attempt_count=1)
    source = {"provider_id": "tushare_proxy_moat", "source_id": "tushare_proxy", "vendor": "tushare_proxy"}
    data = {"rd_summary": "2026-06-30 研发费用 1.00 亿元", "research_and_development": {"period": "2026-06-30", "ann_date": "2026-08-01", "expense": 1e8}}
    if dimension == "3_macro":
        data = {"observations": [{"date": "2026-09-24", "metric": "Shibor overnight", "value": 1.2}]}
    preferred = {"ticker": task.symbol, "data": data, "source": "tushare_proxy", "_source": source,
                 "field_sources": {key: source["provider_id"] for key in data},
                 "_source_trace": [{"source_id": "tushare_proxy", "status": "available"}]}
    receipt = {"dimension": dimension, "symbol": task.symbol, "as_of_date": AS_OF.isoformat(),
               "result": preferred, "trace": preferred["_source_trace"]}
    packet = {"status": "missing_dependency", "reason_code": "archive_dependency_missing",
              "scope": {"symbol": task.symbol, "as_of_date": AS_OF.isoformat()},
              "preferred_source": {**receipt, "binding_hash": canonical_hash(receipt)}}
    gap = UziSnapshotAdapter().disclosed_gap(symbol=task.symbol, market=task.market,
        exchange_timezone=task.exchange_timezone, dimension=dimension, as_of_date=AS_OF,
        reason_code="archive_dependency_missing", message="No historical original")
    return task, packet, gap


@pytest.mark.parametrize("dimension", ["3_macro", "14_moat"])
def test_preferred_structured_inputs_survive_missing_archive(dimension):
    task, packet, gap = setup(dimension)
    result = merge_preferred_archive_ingest(gap, packet=packet, task=task, as_of_date=AS_OF, registry=DEFAULT_DIMENSION_REGISTRY)
    actual = result.payload["_uzi_raw_result"]["data"]
    preferred = packet["preferred_source"]["result"]["data"]
    assert all(actual[key] == value for key, value in preferred.items())
    if dimension == "3_macro":
        from research_system.adapters.vendors.tushare_native_rules import MACRO_FIELDS
        assert all(actual[field] == "证据不足" for field in MACRO_FIELDS)
        assert result.payload["_uzi_raw_result"]["_pipeline"]["data_gaps"] == list(MACRO_FIELDS)
    else:
        assert actual == preferred
    assert result.query_manifest["archive_fallback"]["status"] == "missing_dependency"
    assert result.query_manifest["source_trace"][0]["source_id"] == "tushare_proxy"
    assert result.evidence
    assert all(row.published_at <= result.cutoff_at for row in result.evidence)
    assert "scores" not in result.payload["_uzi_raw_result"]["data"]


def test_archive_complements_preferred_without_overwriting_or_modifying_replay():
    task, packet, gap = setup()
    archive_native = {"data": {"rd_summary": "lower", "scores": {"network": 4}}, "source": "archive"}
    packet.update(status="completed", replay={"native_result": archive_native})
    before = deepcopy(packet)
    result = merge_preferred_archive_ingest(gap, packet=packet, task=task, as_of_date=AS_OF, registry=DEFAULT_DIMENSION_REGISTRY)
    data = result.payload["_uzi_raw_result"]["data"]
    assert data["rd_summary"] != "lower"
    assert data["scores"] == {"network": 4}
    assert result.payload["_uzi_archive_derivation_result"] == archive_native
    assert result.payload["_uzi_raw_result"] == expected_native_result(packet)
    assert packet == before


def test_preferred_receipt_tampering_fails_before_ingestion():
    task, packet, gap = setup()
    packet["preferred_source"]["result"]["data"]["rd_summary"] = "tampered"
    with pytest.raises(ValueError, match="binding_invalid"):
        merge_preferred_archive_ingest(gap, packet=packet, task=task, as_of_date=AS_OF, registry=DEFAULT_DIMENSION_REGISTRY)


def test_unavailable_endpoints_preserve_gap_and_attempt_evidence():
    task, packet, gap = setup()
    with patch("research_system.adapters.vendors.tushare_dimension_router.collect_preferred_dimension") as collect:
        def unavailable(*args, **kwargs):
            kwargs["trace"].extend([{"source_id": source, "status": "provider_unavailable"} for source in ["tushare_proxy", "tushare"]])
        collect.side_effect = unavailable
        packet["preferred_source"] = acquire_preferred_archive_source(dimension=task.dimension, symbol=task.symbol, as_of_date=AS_OF, settings=object())
    result = merge_preferred_archive_ingest(gap, packet=packet, task=task, as_of_date=AS_OF, registry=DEFAULT_DIMENSION_REGISTRY)
    assert result is gap
    assert [row["source_id"] for row in result.query_manifest["source_trace"]][:2] == ["tushare_proxy", "tushare"]
