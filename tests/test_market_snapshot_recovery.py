from __future__ import annotations

from datetime import date
from typing import Any

import pytest

from domain_packs.finance_ashare.tools.snapshots.recovery.market import (
    recover_market_snapshot,
)

DAY = date(2026, 11, 12)


def _market(history: dict[str, Any], provider: str, day: date | None) -> dict[str, Any]:
    bar = {"date": DAY.isoformat(), "close": 17, "name": "old"}
    return recover_market_snapshot(
        snapshot={"facts": {"_uzi_raw_result": {"_timeout": True}}},
        recovery={
            "source": {"provider_id": provider},
            "facts": {
                "availability": "available",
                "market_hist": {
                    "bars": [bar],
                    "latest_bar": bar,
                    "adjust": "",
                    **history,
                },
                "market_overview": {
                    "security_name": "new",
                    "latest_price": 999,
                    "pe_ttm": 22,
                    "spot": {"今开": 33},
                },
                "query_window": {"end": DAY.isoformat()},
            },
        },
        symbol="600519",
        as_of_date=day,
    )


@pytest.mark.parametrize(
    ("history", "reason"),
    [
        ({"adjust": None}, "market_hist_not_unadjusted"),
        ({"adjust": "qfq"}, "market_hist_not_unadjusted"),
        ({"bars": [None]}, "invalid_market_hist_bar"),
        ({"bars": [{}]}, "market_hist_bar_date_invalid_or_future"),
        (
            {"latest_bar": {"date": "20261112", "close": 0}},
            "latest_bar_date_or_close_unproven",
        ),
        (
            {"bars": [{"date": "20261113"}]},
            "future_dated_field:market_hist.bars[0].date=2026-11-13",
        ),
    ],
)
def test_history_rejections_do_not_overwrite_original(
    history: dict[str, Any], reason: str
) -> None:
    result = _market(history, "official", DAY)
    assert result["historical_recovery_receipt"]["rejection_reason"] == reason
    assert result["facts"] == {"_uzi_raw_result": {"_timeout": True}}


def test_undated_live_fields_are_audited_in_order() -> None:
    result = _market({}, "official", DAY)
    facts = result["facts"]
    assert facts["name"] == "old" and facts["price"] == 17
    assert "pe_ttm" not in facts
    assert "query_window" not in facts["_uzi_raw_result"]["data"]
    assert [
        row["field"] for row in result["historical_recovery_receipt"]["dropped_fields"]
    ] == [
        "market_overview.security_name",
        "market_overview.pe_ttm",
        "market_overview.latest_price",
    ]


def test_bounded_overview_can_supply_valuation_but_not_close() -> None:
    result = _market({}, "tushare_proxy_market", DAY)
    assert result["facts"]["price"] == 17
    assert result["facts"]["pe_ttm"] == 22
    assert result["historical_recovery_receipt"]["dropped_fields"] == []


def test_live_timeout_uses_spot_quote_without_history_in_raw_data() -> None:
    result = _market({}, "official", None)
    raw = result["facts"]["_uzi_raw_result"]["data"]
    assert raw["code"] == "600519" and raw["price"] == 999
    assert raw["open"] == 33
    assert "market_hist" not in raw and "market_overview" not in raw
    assert "historical_recovery_receipt" not in result
