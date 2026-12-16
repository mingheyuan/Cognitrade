from datetime import date, timedelta
from typing import cast

from domain_packs.finance_ashare.subagents.uzi_methodology import build_features


def technical_features(rows: list[dict[str, object]]) -> dict[str, object]:
    return build_features(
        [
            {
                "symbol": "600000",
                "snapshot_type": "kline",
                "facts": {"market_hist": {"bars": rows}},
            }
        ],
        "600000",
    )


def rising_bars(size: int) -> list[dict[str, object]]:
    return [
        {
            "date": (date(2024, 1, 1) + timedelta(days=i)).isoformat(),
            "close": 100 + i,
            "high": 101 + i,
            "low": 99 + i,
            "volume": 100 + i,
        }
        for i in range(size)
    ]


def test_averages_and_weinstein_stage_have_distinct_windows() -> None:
    bars = rising_bars(260)
    assert "ma_bull_aligned" not in technical_features(bars[:119])
    assert technical_features(bars[:120])["ma_bull_aligned"] is True
    assert "price_above_ma200" not in technical_features(bars[:199])
    assert technical_features(bars[:200])["price_above_ma200"] is True
    assert "stage_num" not in technical_features(bars[:259])
    complete = technical_features(bars[::-1])
    assert complete["stage_num"] == 2
    assert (
        cast(dict[str, str], complete["field_sources"])["stage_num"]
        == "kline_snapshot.history.bars"
    )
    assert complete["ytd_return"] == 259.0


def test_price_extremes_are_required_and_volume_is_independent() -> None:
    bars = rising_bars(23)
    bars[0]["volume"] = None
    assert "vol_amplified" not in technical_features(bars)
    assert technical_features(bars[1:])["vol_amplified"] is True
    for bar in bars[19:]:
        del bar["low"]
    short = technical_features(bars)
    assert "max_drawdown_1y" not in short
    assert short["rsi"] == 100.0


def test_relative_strength_uses_fourteen_changes() -> None:
    bars = rising_bars(15)
    assert "rsi" not in technical_features(bars[:-1])
    for bar in bars:
        bar.update(close=100, low=99, high=101)
    flat = technical_features(bars)
    assert flat["rsi"] == 50.0
    assert flat["rsi_overbought"] is False


def test_duplicate_dates_and_missing_dates_keep_source_order() -> None:
    rows: list[dict[str, object]] = [
        {"日期": "20250102", "收盘": "100", "最高": 101, "最低": 98},
        {"Date": "2025-01-02", "Close": 105, "High": 106, "Low": 100},
        {"date": "2024-12-31", "close": 94, "high": 99, "low": 92},
        {"close": 80, "high": 81, "low": 79},
    ]
    metrics = technical_features(rows)
    assert metrics["ytd_return"] == 5.0
    assert metrics["has_limit_up_recent"] is True


def test_limit_rule_only_observes_last_thirty_changes() -> None:
    bars = rising_bars(32)
    bars[0].update(close=80, high=83, low=79)
    assert technical_features(bars[:-1])["has_limit_up_recent"] is True
    assert technical_features(bars)["has_limit_up_recent"] is False


def test_annual_risk_keeps_twenty_bar_minimum_and_signed_drawdown() -> None:
    bars = rising_bars(20)
    bars[-1].update(close=59, high=87, low=58)
    assert "volatility_1y" not in technical_features(bars[:-1])
    metrics = technical_features(bars)
    assert metrics["max_drawdown_1y"] == -50.0
    assert cast(float, metrics["volatility_1y"]) > 0
