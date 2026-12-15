import pytest

from research_system.market_data.ingestion import SnapshotIngestionService
from research_system.market_data.repository import MarketDataRepository
from research_system.market_data.uzi_adapter import UziSnapshotAdapter
from research_system.market_data.uzi_gate import native_snapshot_usable
from tests.market_data.pit_fixtures import AS_OF, NOW, make_snapshot_input, session

__all__ = ["session"]


@pytest.mark.parametrize("kind, data, error", [
    ("market", {"price": 12.5}, "native required fields missing: name"),
    ("market", {"name": "测试"}, "native required fields missing: price"),
    ("kline", {"ohlcv": []}, "2_kline ohlcv empty"),
])
def test_incomplete_native_market_inputs_are_data_gaps(session, kind, data, error):
    ingest = UziSnapshotAdapter().adapt(
        {
            "snapshot_type": kind, "retrieved_at": NOW.isoformat(),
            "source": {"provider_id": "baostock_market"},
            "facts": {"availability": "available", "_uzi_raw_result": {"data": data}},
        },
        symbol="600519.SH", market="CN_EQUITY", exchange_timezone="Asia/Shanghai", as_of_date=AS_OF,
    )
    assert ingest.status.value == "available"
    snapshot = SnapshotIngestionService(MarketDataRepository(session)).ingest(ingest)
    assert snapshot.status == "data_gap"
    assert snapshot.validation_json["errors"] == [error]
    assert not native_snapshot_usable(snapshot)


@pytest.mark.parametrize("dimension, payload", [
    ("0_basic", {"raw": {"name": "测试", "price": 12.5}}),
    ("2_kline", {"ohlcv": [], "raw": {"ohlcv": [{"close": 12.5}]}}),
    ("2_kline", {"ohlcv": [{"close": 12.5}], "raw": {"ohlcv": []}}),
    ("1_financials", {"raw": {"roe_history": [12.5]}}),
])
def test_native_partial_inputs_remain_available(session, dimension, payload):
    ingest = make_snapshot_input(dimension, payload=payload)
    ingest.validation["adapter"] = "cognitrade_uzi_native_gate_v1"
    snapshot = SnapshotIngestionService(MarketDataRepository(session)).ingest(ingest)
    assert snapshot.status == "available"
    assert snapshot.validation_json["errors"] == []
