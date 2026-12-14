from __future__ import annotations

from copy import deepcopy
from datetime import date, timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from domain_packs.finance_ashare.tools import snapshot_collector as collector
from domain_packs.finance_ashare.vendor.uzi_3_9_2 import source_priority
from research_system.adapters.vendors.tushare_dimension_router import (
    collect_preferred_dimension,
)
from research_system.market_data.repository import MarketDataRepository
from research_system.runtime.platform.settings import Settings
from research_system.strategies.database import StrategyDatabase
from research_system.market_data.contracts import cutoff_at_for_date
from research_system.market_data.ingestion import (
    SnapshotIngestionService,
    snapshot_content_hash,
)
from research_system.market_data.native_projection import project_native_result
from research_system.market_data.uzi_adapter import UziSnapshotAdapter
from research_system.market_data.uzi_gate import native_payload
from research_system.strategies.orchestration import frozen_reference_price_evidence

AS_OF = date(2026, 12, 2)
CUTOFF = cutoff_at_for_date(AS_OF, "Asia/Shanghai")
SYMBOL = "688256.SH"


def _make_bars(count: int, *, end_day: date = AS_OF, start_close: float = 100.0) -> list[dict]:
    bars: list[dict] = []
    start = end_day - timedelta(days=count - 1)
    for idx in range(count):
        day = (start + timedelta(days=idx)).isoformat()
        close = round(start_close + idx * 0.1, 2)
        bars.append(
            {
                "date": day,
                "trade_date": day,
                "open": round(close - 0.5, 2),
                "high": round(close + 1.0, 2),
                "low": round(close - 1.0, 2),
                "close": close,
                "pre_close": round(close - 0.2, 2),
                "pct_change": 0.2,
                "volume": 10000 + idx,
                "amount": 1000000.0 + idx * 1000,
                "name": "寒武纪",
            }
        )
    return bars


def _timeout_env(snapshot_type: str, **kwargs):
    return collector._fetcher_timeout_snapshot(
        query=f"{SYMBOL} test",
        symbol=SYMBOL,
        snapshot_type=snapshot_type,
        timeout_seconds=45.0,
        as_of_date=AS_OF,
        cutoff_at=CUTOFF,
        **kwargs,
    )


def test_11_governance_disabled_in_historical_mode():
    called = False

    def _boom(*args, **kwargs):
        nonlocal called
        called = True
        raise AssertionError("GovernanceSnapshotSkill must not run in historical mode")

    with patch.object(collector, "GovernanceSnapshotSkill", _boom):
        result = _timeout_env("governance")

    assert called is False
    receipt = result.get("historical_recovery_receipt")
    assert receipt["status"] == "disabled_in_historical_mode"
    assert receipt["rejection_reason"] == "live_only_governance_tables_not_pit_safe"
    assert receipt["accepted_fields"] == []
    assert result["facts"]["_uzi_raw_result"]["data"] == {}
    assert result["facts"]["_uzi_raw_result"]["_timeout"] is True


def test_non_recoverable_dimension_timeout_gets_disabled_receipt():
    result = _timeout_env("materials")
    receipt = result.get("historical_recovery_receipt")
    assert receipt["status"] == "disabled_in_historical_mode"
    assert receipt["dimension"] == "8_materials"
    assert receipt["rejection_reason"] == "no_historical_recovery_handler_for_dimension"
    assert result["facts"]["_uzi_raw_result"]["data"] == {} if "facts" in result["historical_recovery_receipt"] else result["facts"]["_uzi_raw_result"]["data"] == {}


def test_0_basic_rejects_efinance_quote_snapshot_fallback_and_future_dates():
    future_bars = _make_bars(5, end_day=date(2026, 12, 12), start_close=150.0)
    fallback_payload = {
        "facts": {
            "availability": "available",
            "source_mode": "quote_snapshot_fallback",
            "market_overview": {
                "security_name": "寒武纪",
                "latest_price": 999.0,
                "pe_dynamic": 120.0,
            },
            "market_hist": {
                "adjust": "",
                "source_mode": "quote_snapshot_fallback",
                "bars": future_bars,
                "latest_bar": future_bars[-1],
            },
        },
        "source": {"provider_id": "efinance_market", "source_id": "efinance_market"},
        "source_trace": [{"provider_id": "efinance_market", "status": "available"}],
    }
    with patch.object(
        collector.MarketSnapshotSkill,
        "run",
        return_value=fallback_payload,
    ):
        result = _timeout_env("market")

    receipt = result["historical_recovery_receipt"]
    assert receipt["status"] == "rejected"
    assert receipt["accepted_fields"] == []
    assert "quote_snapshot_fallback" in receipt["rejection_reason"]
    assert result["facts"]["_uzi_raw_result"]["data"] == {}
    assert "price" not in result["facts"]


def test_0_basic_drops_undated_live_overview_and_verifies_reference_price():
    bars = _make_bars(10, end_day=AS_OF, start_close=200.0)
    latest = bars[-1]
    assert latest["date"] == "2026-12-02"
    expected_close = latest["close"]
    recovered_payload = {
        "facts": {
            "availability": "available",
            "market_overview": {
                "security_name": "寒武纪",
                "latest_price": 888.88,  # stale/live overview mismatch must NOT override latest_bar
                "pe_dynamic": 99.5,
                "pb": 12.3,
                "market_cap": 150000000000.0,
                "float_market_cap": 120000000000.0,
            },
            "market_hist": {
                "adjust": "",
                "start_date": bars[0]["date"],
                "end_date": bars[-1]["date"],
                "bars": bars,
                "latest_bar": latest,
            },
            "query_window": {
                "start": (AS_OF - timedelta(days=30)).isoformat(),
                "end": AS_OF.isoformat(),
            },
        },
        "source": {"provider_id": "baostock_market", "source_id": "baostock_market"},
        "source_trace": [{"provider_id": "baostock_market", "status": "available"}],
    }
    with patch.object(
        collector.MarketSnapshotSkill,
        "run",
        return_value=recovered_payload,
    ):
        snap = _timeout_env("market")

    receipt = snap["historical_recovery_receipt"]
    assert receipt["status"] == "passed"
    assert snap["facts"]["price"] == expected_close
    assert "pe_dynamic" not in snap["facts"]
    assert "pb" not in snap["facts"]
    assert "market_cap_raw" not in snap["facts"]
    dropped = {item["field"]: item["reason"] for item in receipt["dropped_fields"]}
    assert dropped["market_overview.pe_dynamic"] == "undated_live_overview_field_dropped"
    assert dropped["market_overview.pb"] == "undated_live_overview_field_dropped"
    assert dropped["market_overview.market_cap"] == "undated_live_overview_field_dropped"
    assert dropped["market_overview.latest_price"] == "undated_live_overview_field_dropped"
    # Timeout marker preserved in source_trace for Gate #1 audit
    assert any(row.get("error_type") == "fetcher_wave_timeout" for row in snap["source_trace"])

    ingested = UziSnapshotAdapter().adapt(
        snap,
        symbol=SYMBOL,
        market="CN_EQUITY",
        exchange_timezone="Asia/Shanghai",
        as_of_date=AS_OF,
    )
    assert ingested.query_manifest["historical_recovery_receipt"]["status"] == "passed"
    projected = SimpleNamespace(
        dimension="0_basic",
        status=ingested.status.value,
        payload_json=ingested.payload,
        query_manifest_json=ingested.query_manifest,
        validation_json=ingested.validation,
        source_version=ingested.source_version,
    )
    manifest = {
        "manifest_id": "m-1",
        "manifest_hash": "f" * 64,
        "as_of_date": AS_OF.isoformat(),
        "items": [
            {
                "symbol": SYMBOL,
                "bundle_id": "b-1",
                "bundle_manifest_hash": "b" * 64,
                "bundle": {
                    "symbol": SYMBOL,
                    "market": "CN_EQUITY",
                    "as_of_date": AS_OF.isoformat(),
                    "manifest_hash": "b" * 64,
                    "items": [
                        {
                            "dimension_id": "0_basic",
                            "snapshot_id": "snap-0",
                            "content_hash": "a" * 64,
                        }
                    ],
                },
                "snapshots": [
                    {
                        "dimension_id": "0_basic",
                        "snapshot_id": "snap-0",
                        "symbol": SYMBOL,
                        "snapshot_date": AS_OF.isoformat(),
                        "content_hash": "a" * 64,
                        "facts": {
                            **native_payload(projected),
                            "_uzi_raw_result": project_native_result(projected),
                            "_market_data_audit": {"normalized_payload": ingested.payload},
                        },
                        "query_manifest": ingested.query_manifest,
                        "source_refs": [
                            {
                                "id": f"ref-{idx}",
                                "provider": ev.provider,
                                "content_hash": ev.content_hash,
                            }
                            for idx, ev in enumerate(ingested.evidence)
                        ],
                    }
                ],
            }
        ],
    }
    content = {
        "results": [
            {
                "symbol": "688256",
                "raw": {
                    "dimensions": {
                        "0_basic": {
                            "data": {"code": SYMBOL, "price": expected_close}
                        }
                    }
                },
            }
        ]
    }
    proof = frozen_reference_price_evidence(manifest, "688256", content)
    assert proof["status"] == "verified", proof
    assert proof["price"] == expected_close


def test_2_kline_dual_track_qfq_and_unadjusted_and_future_bar_rejected():
    qfq_bars = _make_bars(265, end_day=AS_OF, start_close=180.0)
    raw_bars = _make_bars(265, end_day=AS_OF, start_close=175.0)
    dual_payload = {
        "facts": {
            "availability": "available",
            "ohlcv": qfq_bars,
            "ohlcv_adjustment": "qfq",
            "_unadjusted_ohlcv": raw_bars,
            "indicators": {"ma20": 201.5},
            "stage": "bullish",
            "ma5": 205.0,
            "price_change_1m": 5.2,
            "price_change_3m": 12.4,
            "query_window": {
                "start": (AS_OF - timedelta(days=550)).isoformat(),
                "end": AS_OF.isoformat(),
            },
        },
        "source": {"provider_id": "tushare_proxy", "source_id": "tushare_proxy"},
        "source_trace": [{"provider_id": "tushare_proxy", "status": "available"}],
    }
    with patch.object(
        collector.KlineSnapshotSkill,
        "run",
        return_value=dual_payload,
    ):
        snap = _timeout_env("kline")

    assert snap["historical_recovery_receipt"]["status"] == "passed"
    assert snap["quality_status"] == "available"
    assert len(snap["facts"]["ohlcv"]) == 265
    assert snap["facts"]["ohlcv_adjustment"] == "qfq"
    assert len(snap["facts"]["_unadjusted_ohlcv"]) == 265
    assert snap["facts"]["_unadjusted_ohlcv"][-1]["close"] == raw_bars[-1]["close"]
    assert snap["facts"]["_uzi_raw_result"]["_unadjusted_ohlcv"][-1]["close"] == raw_bars[-1]["close"]
    assert snap["facts"]["_uzi_raw_result"]["data"]["ma5"] == 205.0
    assert any(row.get("error_type") == "fetcher_wave_timeout" for row in snap["source_trace"])

    # When _unadjusted_ohlcv is absent on qfq payload, NEVER fabricate unadjusted track
    qfq_only_payload = deepcopy(dual_payload)
    del qfq_only_payload["facts"]["_unadjusted_ohlcv"]
    with patch.object(
        collector.KlineSnapshotSkill,
        "run",
        return_value=qfq_only_payload,
    ):
        snap_qfq = _timeout_env("kline")

    assert snap_qfq["historical_recovery_receipt"]["status"] == "passed"
    assert snap_qfq["facts"]["ohlcv_adjustment"] == "qfq"
    assert "_unadjusted_ohlcv" not in snap_qfq["facts"]
    ingested_qfq = UziSnapshotAdapter().adapt(
        snap_qfq,
        symbol=SYMBOL,
        market="CN_EQUITY",
        exchange_timezone="Asia/Shanghai",
        as_of_date=AS_OF,
    )
    assert ingested_qfq.query_manifest["coverage"]["ohlcv_adjustment"] == "qfq"

    # Even 1 future bar rejects overall recovery with zero recovered fields
    leaking_payload = deepcopy(dual_payload)
    leaking_payload["facts"]["ohlcv"][-1]["date"] = "2026-12-03"
    leaking_payload["facts"]["ohlcv"][-1]["trade_date"] = "2026-12-03"
    with patch.object(
        collector.KlineSnapshotSkill,
        "run",
        return_value=leaking_payload,
    ):
        rejected = _timeout_env("kline")

    assert rejected["historical_recovery_receipt"]["status"] == "rejected"
    assert "future_dated_field" in rejected["historical_recovery_receipt"]["rejection_reason"]
    assert rejected["facts"]["_uzi_raw_result"]["data"] == {}
    assert "ohlcv" not in rejected["facts"]


def test_10_valuation_12_capital_flow_16_lhb_historical_rules():
    # 10_valuation accepts verified 0_basic and rejects missing/future 0_basic
    ok_basic = {
        "0_basic": {
            "source": "tushare",
            "data": {
                "price": 200.0,
                "pe_ttm": 55.2,
                "pb": 6.4,
                "market_cap_raw": 8.5e10,
                "industry": "半导体",
            },
        }
    }
    val_ok = _timeout_env("valuation", dependencies=ok_basic)
    assert val_ok["historical_recovery_receipt"]["status"] == "passed"
    assert val_ok["facts"]["pe"] == "55.2"
    assert val_ok["quality_status"] in {"available", "degraded"}
    assert val_ok["native_quality_status"] in {"full", "partial"}

    bad_basic = _timeout_env("valuation", dependencies={})
    assert bad_basic["historical_recovery_receipt"]["status"] == "rejected"
    assert bad_basic["facts"]["_uzi_raw_result"]["data"] == {}

    # 12_capital_flow passes bounded data and rejects future row
    cf_ok_payload = {
        "facts": {
            "availability": "available",
            "main_fund_flow_20d": [{"date": "2026-12-02", "net_inflow": 1200.0}],
            "query_window": {"start": "2026-11-01", "end": "2026-12-02"},
        },
        "source": {"provider_id": "tushare_capital_flow", "source_id": "tushare"},
        "source_trace": [{"provider_id": "tushare_capital_flow", "status": "available"}],
    }
    with patch.object(
        collector.CapitalFlowSnapshotSkill,
        "run",
        return_value=cf_ok_payload,
    ):
        cf_ok = _timeout_env("capital_flow")
    assert cf_ok["historical_recovery_receipt"]["status"] == "passed"

    cf_bad = deepcopy(cf_ok_payload)
    cf_bad["facts"]["main_fund_flow_20d"].append({"date": "2026-12-05", "net_inflow": 50.0})
    with patch.object(
        collector.CapitalFlowSnapshotSkill,
        "run",
        return_value=cf_bad,
    ):
        cf_rej = _timeout_env("capital_flow")
    assert cf_rej["historical_recovery_receipt"]["status"] == "rejected"
    assert "main_fund_flow_20d" not in cf_rej["facts"]

    # 16_lhb rejects non-empty lhb_statistics & passes bounded records
    lhb_bad_payload = {
        "facts": {
            "availability": "available",
            "lhb_count_30d": 1,
            "lhb_records": [{"trade_date": "2026-12-01"}],
            "lhb_statistics": [{"recent_1y_count": 5}],
        },
        "source": {"provider_id": "tushare", "source_id": "tushare"},
        "source_trace": [{"provider_id": "tushare", "status": "available"}],
    }
    with patch.object(collector.LHBSnapshotSkill, "run", return_value=lhb_bad_payload):
        lhb_rej = _timeout_env("lhb")
    assert lhb_rej["historical_recovery_receipt"]["status"] == "rejected"
    assert lhb_rej["historical_recovery_receipt"]["rejection_reason"] == "lhb_statistics_live_only"

    lhb_ok_payload = deepcopy(lhb_bad_payload)
    lhb_ok_payload["facts"]["lhb_statistics"] = []
    lhb_ok_payload["facts"]["latest_lhb_date"] = "2026-12-01"
    with patch.object(collector.LHBSnapshotSkill, "run", return_value=lhb_ok_payload):
        lhb_ok = _timeout_env("lhb")
    assert lhb_ok["historical_recovery_receipt"]["status"] == "passed"


def test_receipt_and_wave_timing_persist_in_hash_verified_snapshot(tmp_path):
    db = StrategyDatabase(f"sqlite:///{tmp_path / 'pit_receipts.db'}")
    db.create_schema()
    adapter = UziSnapshotAdapter()

    qfq_bars = _make_bars(265, end_day=AS_OF, start_close=180.0)
    raw_bars = _make_bars(265, end_day=AS_OF, start_close=175.0)
    with patch.object(
        collector.KlineSnapshotSkill,
        "run",
        return_value={
            "facts": {
                "availability": "available",
                "ohlcv": qfq_bars,
                "ohlcv_adjustment": "qfq",
                "_unadjusted_ohlcv": raw_bars,
                "query_window": {
                    "start": (AS_OF - timedelta(days=550)).isoformat(),
                    "end": AS_OF.isoformat(),
                },
            },
            "source": {"provider_id": "tushare_proxy", "source_id": "tushare_proxy"},
            "source_trace": [{"provider_id": "tushare_proxy", "status": "available"}],
        },
    ):
        passed_snap = _timeout_env("kline")

    with patch.object(collector, "GovernanceSnapshotSkill", side_effect=AssertionError("disabled")):
        disabled_snap = _timeout_env("governance")

    with patch.object(collector.LHBSnapshotSkill, "run", return_value=None):
        rejected_snap = _timeout_env("lhb")

    with db.session() as session:
        repo = MarketDataRepository(session)
        ingestion = SnapshotIngestionService(repo)
        for snap in (passed_snap, disabled_snap, rejected_snap):
            item = adapter.adapt(
                snap,
                symbol=SYMBOL,
                market="CN_EQUITY",
                exchange_timezone="Asia/Shanghai",
                as_of_date=AS_OF,
            )
            stored = ingestion.ingest(item)
            recomputed = snapshot_content_hash(
                symbol=stored.symbol,
                market=stored.market,
                exchange_timezone=stored.exchange_timezone,
                dimension=stored.dimension,
                contract_version=stored.contract_version,
                as_of_date=stored.as_of_date,
                status=stored.status,
                evidence_grade=stored.evidence_grade,
                payload=stored.payload_json,
                effective_at=stored.effective_at,
                published_at=stored.published_at,
                source_version=stored.source_version,
                source_priority=stored.source_priority,
                query_manifest=stored.query_manifest_json,
                field_sources=stored.field_sources_json,
                series_hashes=[ingestion._series_point_hash(item, pt) for pt in item.series_points],
            )
            assert stored.content_hash == recomputed
            assert "historical_recovery_receipt" in stored.query_manifest_json
            assert "wave_timing" in stored.query_manifest_json
            assert stored.query_manifest_json["wave_timing"]["timed_out"] is True
    db.close()


def test_wave_2_1_timing_metadata_does_not_break_source_trace():
    settings = Settings.from_env(Path(__file__).resolve().parents[1]).model_copy(
        update={"tushare_proxy_token": "", "tushare_token": "unit-test-token"}
    )
    from time import monotonic

    token = source_priority._SOURCE_DEADLINE.set(monotonic() + 30.0)
    try:
        with patch(
            "research_system.adapters.vendors.tushare_dimension_router.create_tushare_client",
            return_value=SimpleNamespace(timeout=15.0),
        ), patch(
            "research_system.adapters.vendors.tushare_dimension_router._basic",
            return_value={"price": 100.0},
        ):
            routed = collect_preferred_dimension(
                dimension="0_basic",
                ticker=SYMBOL,
                settings=settings,
            )
    finally:
        source_priority._SOURCE_DEADLINE.reset(token)
    assert len(routed["_source_trace"]) == 1
    assert "elapsed_ms" in routed["_source_trace"][0]
    assert "wave_deadline_remaining_s" in routed["_source_trace"][0]
    assert routed["_source_trace"][0]["status"] == "available"
    assert source_priority._WAVE_TIMING_LOGGER is not None
