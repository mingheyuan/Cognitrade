from datetime import date

import pytest

from research_system.strategies.backtesting.instruments import InstrumentResolver
from research_system.strategies.backtesting.market_data_gateway import MarketDataGateway
from research_system.strategies.errors import StrategyDomainError

START = date(2026, 3, 2)
END = date(2026, 3, 4)


def test_missing_open_keeps_the_frozen_and_legacy_price_rules_distinct() -> None:
    gateway = MarketDataGateway(
        series_loader=lambda *_: [None, "note", {"日期": END.isoformat(), "收盘": 3.5}]
    )
    stock = InstrumentResolver.resolve_stock("600001")
    frozen = gateway.get_frozen_series(
        stock, start_date=START, end_date=END, as_of_date=END
    )
    legacy = gateway.get_series(stock, start_date=START, end_date=END, as_of_date=END)
    assert frozen.bars[0]["open"] is None
    assert frozen.degraded_reasons == ("real_open_missing:2026-03-04",)
    assert legacy.bars[0]["open"] == legacy.bars[0]["close"] == 3.5
    assert legacy.degraded_reasons == ()


def test_same_day_conflicts_are_rejected_for_frozen_prices() -> None:
    gateway = MarketDataGateway(
        series_loader=lambda *_: [
            {"date": END, "close": 10},
            {"date": END, "close": 11},
        ]
    )
    stock = InstrumentResolver.resolve_stock("600001")
    with pytest.raises(StrategyDomainError) as exc:
        gateway.get_frozen_series(stock, start_date=START, end_date=END, as_of_date=END)
    assert exc.value.code == "market_duplicate_date_conflict"
    assert exc.value.details == {"date": "2026-03-04"}
    assert (
        gateway.get_series(stock, start_date=START, end_date=END, as_of_date=END).bars[
            0
        ]["close"]
        == 11
    )


def test_fund_report_limits_nav_history_and_status_inheritance() -> None:
    sources: list[dict[str, object]] = [
        {
            "report_as_of": "2026-03-03",
            "source": {
                "purchase_status": "暂停申购",
                "redemption_status": "开放赎回",
                "nav_history": [
                    False,
                    {"date": START, "unit_nav": 1.2},
                    {
                        "净值日期": "2026-03-03",
                        "单位净值": 1.3,
                        "purchase_status": "开放",
                    },
                    {"date": END, "unit_nav": 9},
                ],
            },
        },
        {"report_as_of": "2026-03-05", "nav_history": [{"date": END, "unit_nav": 7}]},
    ]
    series = MarketDataGateway().get_series(
        InstrumentResolver.resolve_fund({"fund_type": "混合型"}, code="001234"),
        start_date=START,
        end_date=END,
        as_of_date=END,
        fund_sources=sources,
    )
    assert [
        (row["date"], row["close"], row["purchase_open"], row["redemption_open"])
        for row in series.bars
    ] == [("2026-03-02", 1.2, False, True), ("2026-03-03", 1.3, True, True)]
    assert series.degraded_reasons == ()


def test_bundle_uses_first_populated_price_section_and_its_source() -> None:
    class Published:
        def get_market_data(
            self, query: str, *, refresh: bool, as_of_date: date
        ) -> dict[str, object]:
            assert (query, refresh, as_of_date) == ("600001", False, END)
            return {
                "sections": {
                    "kline": {
                        "bars": [],
                        "ohlcv": [None, {"date": END, "close": 10}],
                        "history": {"bars": [{"date": END, "close": 11}]},
                    }
                },
                "sources": {"kline": {"origin": "bundle"}},
            }

    series = MarketDataGateway(Published()).get_series(
        InstrumentResolver.resolve_stock("600001"),
        start_date=START,
        end_date=END,
        as_of_date=END,
    )
    assert series.source == {"origin": "bundle"}
    assert series.bars[0]["close"] == 10
