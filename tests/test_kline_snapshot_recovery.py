from __future__ import annotations

from datetime import date, timedelta
from typing import Any

import pytest

from domain_packs.finance_ashare.tools.snapshots.recovery.kline import (
    recover_kline_snapshot,
)

DAY = date(2026, 11, 12)


def _bars() -> list[dict[str, object]]:
    return [
        {"date": (DAY - timedelta(days=259 - i)).isoformat(), "close": 100 + i}
        for i in range(260)
    ]


def _recover(facts: dict[str, Any], day: date | None) -> dict[str, Any]:
    return recover_kline_snapshot(
        snapshot={"facts": {"_uzi_raw_result": {"_timeout": True}}},
        recovery={"source": {"provider_id": "official"}, "facts": facts},
        symbol="600519",
        as_of_date=day,
    )


@pytest.mark.parametrize(
    ("overrides", "reason"),
    [
        ({"ohlcv": _bars()[:-1]}, "kline_bars_lt_260"),
        (
            {"source_mode": "quote_snapshot_fallback"},
            "quote_snapshot_fallback_not_pit_safe",
        ),
        ({"_unadjusted_ohlcv": [None]}, "invalid__unadjusted_ohlcv_bar"),
        (
            {"_unadjusted_ohlcv": [{"trade_date": "invalid"}]},
            "_unadjusted_ohlcv_bar_date_invalid_or_future",
        ),
        (
            {"_unadjusted_ohlcv": [{"date": "20261113"}]},
            "future_dated_field:_unadjusted_ohlcv[0].date=2026-11-13",
        ),
    ],
)
def test_historical_series_constraints(overrides: dict[str, Any], reason: str) -> None:
    result = _recover({"ohlcv": _bars(), **overrides}, DAY)
    assert result["historical_recovery_receipt"]["rejection_reason"] == reason
    assert result["facts"]["_uzi_raw_result"] == {"_timeout": True}


def test_adjusted_and_original_bars_have_distinct_provenance() -> None:
    bars = _bars()
    raw = _bars()
    raw[-1]["close"] = 44
    facts = {
        "ohlcv": bars,
        "ohlcv_adjustment": " QFQ ",
        "_unadjusted_ohlcv": raw,
        "ma5": 44,
        "_uzi_raw_result": {"data": {"ma5": 21, "ma20": 22}},
        "query_window": {"end": "20261112"},
    }
    result = _recover(facts, DAY)
    recovered = result["facts"]
    assert recovered["ohlcv_adjustment"] == "qfq"
    assert recovered["ohlcv"] == recovered["kline_daily"] == bars
    assert recovered["ohlcv"][0] is not recovered["kline_daily"][0]
    assert recovered["_unadjusted_ohlcv"] == raw
    assert recovered["ma5"] == 44 and recovered["ma20"] == 22
    assert "query_window" not in recovered["_uzi_raw_result"]["data"]
    assert result["historical_recovery_receipt"]["accepted_fields"][-2:] == [
        "query_window",
        "_unadjusted_ohlcv",
    ]


def test_history_supplies_full_series_when_display_is_short() -> None:
    bars = _bars()
    source = {"ohlcv": bars[:-1], "history": {"bars": bars, "adjust": ""}}
    result = _recover(source, DAY)
    assert result["facts"]["ohlcv"] == bars
    assert result["facts"]["_unadjusted_ohlcv"] == bars
    assert "history" not in result["facts"]["_uzi_raw_result"]["data"]


def test_live_display_recovery_only_uses_full_series() -> None:
    bars = _bars()
    short = _recover({"ohlcv": bars[:-1]}, None)
    assert "ohlcv" not in short["facts"]
    full = _recover({"ohlcv": bars}, None)
    assert full["facts"]["_uzi_raw_result"]["data"]["ohlcv"] == bars
    assert "historical_recovery_receipt" not in full
