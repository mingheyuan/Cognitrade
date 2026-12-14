from copy import deepcopy
from datetime import date

from research_system.market_data.uzi_adapter import UziSnapshotAdapter
from research_system.runtime import event_store


def _adapt(snapshot):
    return UziSnapshotAdapter().adapt(
        snapshot, symbol="002371.SZ", market="CN_EQUITY",
        exchange_timezone="Asia/Shanghai", as_of_date=date(2026, 9, 24),
    )


def _snapshot(data, sources, *, native_sources=None, recovered=None):
    envelope = {"data": data, "source": "native.fixture"}
    if native_sources is not None:
        envelope["field_sources"] = native_sources
    return {
        "snapshot_type": "market", "quality_status": "available",
        "retrieved_at": "2026-09-24T07:00:00Z",
        "source": {"provider_id": "mixed.snapshot"},
        "field_sources": sources,
        "facts": {"_uzi_raw_result": envelope, **(recovered or {})},
    }


def test_ingestion_retains_mixed_providers_and_derived_lineage_without_mutation():
    derived = {"provider": "host.calculation", "origin": "derived",
               "source_snapshot_ids": ["input-1"], "evidence_ids": ["proof-1"]}
    snapshot = _snapshot(
        {"price": 100, "industry": "设备", "market_cap_raw": 1000,
         "valuation": {"pe": 20}},
        {"price": "tushare_proxy_market", "industry": "cninfo.industry_change",
         "market_cap_raw": derived, "valuation.pe": "tushare_market"},
    )
    original = deepcopy(snapshot)
    ingest = _adapt(snapshot)
    assert ingest.field_sources["$"] == "mixed.snapshot"
    assert ingest.field_sources["raw.price"] == "tushare_proxy_market"
    assert ingest.field_sources["raw.industry"] == "cninfo.industry_change"
    assert ingest.field_sources["raw.valuation.pe"] == "tushare_market"
    assert ingest.field_sources["raw.market_cap_raw"] == derived
    assert ingest.field_sources["_uzi_raw_result.data.price"] == "tushare_proxy_market"
    assert snapshot == original
    ingest.field_sources["raw.market_cap_raw"]["evidence_ids"].append("output-only")
    assert snapshot == original


def test_recovery_source_does_not_relabel_the_native_empty_value():
    snapshot = _snapshot(
        {"price": None, "industry": "设备"},
        {"price": "tushare_proxy_market", "industry": "cninfo.industry_change"},
        native_sources={"price": "native.failed_quote"},
        recovered={"price": 100},
    )
    ingest = _adapt(snapshot)
    assert ingest.payload["raw"]["price"] == 100
    assert ingest.payload["_uzi_raw_result"]["data"]["price"] is None
    assert ingest.field_sources["raw.price"] == "tushare_proxy_market"
    assert ingest.field_sources["_uzi_raw_result.data.price"] == "native.failed_quote"


def test_observation_prefers_explicit_raw_source_over_normalized_canonical_source(monkeypatch):
    snapshot = _snapshot(
        {"price": 100, "industry": "设备", "market_cap": 1000},
        {"market_cap": "host.normalized", "raw.market_cap": "tushare_proxy_market",
         "industry": "tushare_market"},
    )
    ingest = _adapt(snapshot)
    events = []
    monkeypatch.setattr(event_store, "telemetry_enabled", lambda: True)
    monkeypatch.setattr(event_store, "telemetry_event", lambda name, **kwargs: events.append((name, kwargs)))
    event_store.observe_data_fields(
        payload=ingest.payload, field_sources=ingest.field_sources,
        attributes={"dimension": "0_basic", "origin": "provider"},
    )
    fields = {event[1]["attributes"]["field_path"]: event[1]["attributes"]
              for event in events if event[0] == "data.field"}
    assert fields["raw.market_cap"]["provider"] == "tushare_proxy_market"
    assert fields["raw.market_cap"]["source_binding"] == "raw.market_cap"
    assert fields["raw.industry"]["provider"] == "tushare_market"
    assert fields["raw.industry"]["source_scope"] == "field"


def test_price_evidence_only_overrides_copied_replay_fields():
    snapshot = _snapshot(
        {"ohlcv": [{"date": "2026-09-24", "close": 100}],
         "adjustment_factors": [{"date": "2026-09-01", "factor": 1.1}]},
        {"ohlcv": "tushare_proxy_kline", "adjustment_factors": "native.factors"},
    )
    snapshot["snapshot_type"] = "kline"
    snapshot["facts"]["price_evidence"] = {
        "status": "available", "corporate_actions": [], "adjustment_factors": [],
        "field_sources": {"adjustment_factors": "baostock.query_adjust_factor",
                          "corporate_actions": "baostock.query_dividend_data"},
    }
    original = deepcopy(snapshot)
    ingest = _adapt(snapshot)
    assert ingest.field_sources["ohlcv"] == "tushare_proxy_kline"
    assert ingest.field_sources["raw.adjustment_factors"] == "baostock.query_adjust_factor"
    assert ingest.field_sources["adjustment_factors"] == "baostock.query_adjust_factor"
    assert ingest.field_sources["_uzi_raw_result.data.adjustment_factors"] == "native.factors"
    assert ingest.payload["raw"]["adjustment_factors"] == []
    assert ingest.payload["_uzi_raw_result"]["data"]["adjustment_factors"]
    assert snapshot == original


def test_array_field_bindings_keep_scopes_for_wildcards_and_exact_indices():
    snapshot = _snapshot(
        {"rows": [{"price": 100, "volume": 20}, {"price": 101, "volume": 30}]},
        {"rows.*.price": "tushare_proxy_market", "rows.0.volume": "tushare_market"},
    )
    ingest = _adapt(snapshot)
    assert ingest.field_sources["raw.rows.*.price"] == "tushare_proxy_market"
    assert ingest.field_sources["_uzi_raw_result.data.rows.*.price"] == "tushare_proxy_market"
    assert ingest.field_sources["raw.rows.0.volume"] == "tushare_market"
