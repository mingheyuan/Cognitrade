from datetime import date, timedelta
from statistics import mean
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from research_system.adapters.vendors.tushare_dimension_router import _merge_first, has_data
from research_system.adapters.vendors.provider_execution import _merge_preferred_fields
from domain_packs.finance_ashare.vendor.uzi_3_9_2.source_priority import _merge_native_missing
from domain_packs.finance_ashare.tools.snapshot_collector import _point_in_time_uzi_projection


@pytest.mark.parametrize("empty", [None, "", "  ", "—", "-", "n/a", "N/A", "无数据", "暂无", "null", "NaN", [], {}])
def test_native_empty_sentinels_allow_official_and_other_sources_to_fill(empty):
    first, second = {"value": empty, "zero": 0, "flag": False}, {"value": 42, "zero": 9, "flag": True}
    expected = {"value": 42, "zero": 0, "flag": False}
    assert not has_data(empty)
    assert _merge_first(first, second) == expected
    sources = {}
    assert _merge_preferred_fields(first, second, "official", sources) == expected
    assert sources == {"value": "official"}
    result = _merge_native_missing({"data": first, "source": "proxy"}, {"data": second, "source": "other"})
    assert result["data"] == expected
    assert result["field_sources"]["value"] == "other"


def test_retained_daily_bars_produce_native_technical_fields_without_network():
    bars = [{"date": (date(2025, 1, 1) + timedelta(days=i)).isoformat(),
             "open": 100 + i, "high": 102 + i, "low": 98 + i,
             "close": 101 + i, "volume": 1000 + i} for i in range(300)]
    with patch("requests.sessions.Session.request", side_effect=AssertionError("network forbidden")):
        result = _point_in_time_uzi_projection("kline", {"history": {"bars": bars, "adjust": ""}})
    assert result["ma5"] == mean(row["close"] for row in bars[-5:])
    assert result["rsi"] == "100"
    assert result["indicators"]["rsi_14"] == pytest.approx(100, abs=1e-5)
    assert result["indicators"]["kdj_k"] is not None
    assert result["indicators"]["obv"] > 0
    assert len(result["candles_60d"]) == 60
    assert result["candles_60d"][-1]["close"] == 400
    assert result["stage"] == "Stage 2 上升"
    assert result["chip_distribution"] == {}
    assert result["kline_daily"] == bars
    assert "volatility" in result["kline_stats"]


def test_incomplete_bars_do_not_generate_fabricated_native_candles():
    result = _point_in_time_uzi_projection("kline", {"history": {"bars": [{"date": "2026-09-24", "close": 10}]}})
    assert "candles_60d" not in result
    assert "indicators" not in result


def test_chip_mapping_preserves_native_median_and_concentration_units():
    from research_system.adapters.vendors.tushare_kline_enrichment import enrich_kline
    rows = [{"trade_date": "20260923", "winner_rate": 65, "weight_avg": 99,
             "cost_5pct": 5, "cost_15pct": 8, "cost_50pct": 10, "cost_85pct": 12, "cost_95pct": 15},
            {"trade_date": "20260924", "winner_rate": 90, "cost_50pct": 100},
            {"trade_date": "20261001", "winner_rate": 100, "cost_50pct": 200}]
    q = SimpleNamespace(target=date(2026, 9, 24), cutoff_at="2026-09-24T18:00:00+08:00", rows=lambda *a, **kw: rows)
    result = enrich_kline(q, "002371.SZ", {})
    chip = result["chip_distribution"]
    assert chip["profit_ratio"] == pytest.approx(.65)
    assert chip["avg_cost"] == 10
    assert chip["weighted_average_cost"] == 99
    assert chip["concentration_70"] == pytest.approx(.2)
    assert chip["concentration_90"] == pytest.approx(.5)
    assert chip["observed_date"] == "2026-09-23"
    assert len(chip["history_30d"]) == 1
    assert result["_field_provenance"]["chip_distribution.history_30d"]["origin"] == "derived"


def test_chip_date_without_observations_does_not_claim_data():
    from research_system.adapters.vendors.tushare_kline_enrichment import enrich_kline
    q = SimpleNamespace(target=date(2026, 9, 24), rows=lambda *a, **kw: [{"trade_date": "20260924"}])
    assert enrich_kline(q, "002371.SZ", {}) == {}


def test_merge_preferred_fields_preserves_unadjusted_empty_string_adjust():
    primary = {"market_hist": {"adjust": "", "bars": [{"close": 100.0}]}}
    sources = {}
    accumulated = _merge_preferred_fields({}, primary, "tushare_proxy_market", sources)
    assert accumulated["market_hist"]["adjust"] == ""
    assert sources["market_hist.adjust"] == "tushare_proxy_market"

    secondary = {"market_hist": {"adjust": "qfq", "latest_bar": {"adjustflag": "3"}}}
    accumulated = _merge_preferred_fields(accumulated, secondary, "baostock_market", sources)
    assert accumulated["market_hist"]["adjust"] == ""
    assert sources["market_hist.adjust"] == "tushare_proxy_market"
    assert accumulated["market_hist"]["latest_bar"]["adjustflag"] == "3"
