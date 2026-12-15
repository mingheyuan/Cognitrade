from __future__ import annotations

from copy import deepcopy

import pytest

from domain_packs.finance_ashare.tools.snapshots.pit import (
    calculate_kline_indicators,
    parse_historical_facts,
)


def test_basic_preserves_raw_yuan_and_displays_yi() -> None:
    facts = {"market_overview": {"market_cap": 123456789, "security_name": "示例"}}
    result = parse_historical_facts("market", facts)
    assert result["market_cap_raw"] == 123456789
    assert result["market_cap"] == "1.23亿"
    assert result["name"] == "示例"


def test_financial_display_units_and_period_order() -> None:
    rows = [
        {"报告期": "2025-12-31", "营业总收入": "1.25万亿", "净利润": "3,500万", "净资产收益率": "9.97%"},
        {"年份": "2024", "营业收入": "25,000,000元", "归母净利润": "2.23亿", "roe": "7.5%"},
        {"净利润": "5亿"},
    ]
    original = deepcopy(rows)
    result = parse_historical_facts("fundamental", {"financial_abstract_history": rows})
    assert result["financial_years"] == ["2025-12-31", "2024"]
    assert result["revenue_history"] == [12500.0, 0.25]
    assert result["net_profit_history"] == [pytest.approx(0.35), 2.23]
    assert result["roe_history"] == [9.97, 7.5]
    assert rows == original


@pytest.mark.parametrize(("history", "expected"), [({}, None), ({"adjust": ""}, "none"), ({"adjust": "qfq"}, "qfq")])
def test_adjustment_requires_declared_request(history: dict[str, str], expected: str | None) -> None:
    result = parse_historical_facts("kline", {"history": history})
    assert result["ohlcv_adjustment"] == expected


def test_preferred_bars_are_independent_copies() -> None:
    bars = [{"close": 5.5}]
    incoming = {"_uzi_raw_result": {"_source": {"source_id": "tushare_proxy"}, "data": {"ohlcv": bars}}}
    result = parse_historical_facts("kline", incoming)
    assert result["kline_daily"] == bars
    bars[0]["close"] = 8
    assert result["kline_daily"] == [{"close": 5.5}]


@pytest.mark.parametrize(("size", "direction", "stage", "alignment"), [
    (199, 1, "insufficient_history", "insufficient_history"),
    (259, 1, "insufficient_history", "bullish"),
    (260, 1, "Stage 2", "bullish"),
    (260, 0, "Stage 1", "mixed"),
    (260, -1, "Stage 4", "bearish"),
])
def test_history_windows(size: int, direction: int, stage: str, alignment: str) -> None:
    result = calculate_kline_indicators([{"close": 270 + direction * day} for day in range(size)])
    assert result["stage"] == stage
    assert result["ma_align"] == alignment


def test_valuation_percentile_uses_positive_observations_only() -> None:
    rows = [{"pe_ttm": v} for v in ("3", 6, 9, 0, -1, "—", None)]
    result = parse_historical_facts("valuation", {"valuation": {"pe": 6, "history": rows}})
    assert result["pe_quantile"] == 66.67
    assert result["pb_quantile"] is None
    assert result["pe_history"] == rows


def test_native_valuation_policy_retains_existing_selection() -> None:
    raw = {"_source": {"source_id": "cninfo"}, "_valuation_source_policy": "pinned", "data": {"pe": 5}}
    result = parse_historical_facts("valuation", {"_uzi_raw_result": raw, "valuation": {"pe": 9}})
    assert result == {"pe": 5}
