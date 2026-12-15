from domain_packs.finance_ashare import snapshot_facts
from domain_packs.finance_ashare.tools import snapshots
from domain_packs.finance_ashare.tools.snapshots import pit, quality
from research_system.contracts.dimensions import SNAPSHOT_TYPES


def test_acquisition_and_projection_share_dimension_names() -> None:
    mapping = snapshots.UZI_FETCHER_BY_SNAPSHOT_TYPE
    assert mapping is snapshot_facts.UZI_FETCHER_BY_SNAPSHOT_TYPE
    assert tuple(mapping.items()) == tuple((v, k) for k, v in SNAPSHOT_TYPES.items())
    assert pit.parse_historical_facts is snapshot_facts.parse_historical_facts
    assert pit.calculate_kline_indicators is snapshot_facts.calculate_kline_indicators
    assert quality.missing_dimension_value is snapshot_facts.missing_dimension_value


def test_basic_alias_distinguishes_an_observed_zero_from_missing() -> None:
    facts = {"market_cap": 0, "market_cap_raw": 150_000_000}
    projected = snapshot_facts.project_native_aliases("market", facts)
    assert projected["market_cap"] == 0
    assert projected is not facts
    projected = snapshot_facts.project_native_aliases(
        "market", {"market_cap_raw": 150_000_000}
    )
    assert projected["market_cap"] == "1.50亿"


def test_provider_bars_are_not_aliased_by_the_native_daily_field() -> None:
    bars = [{"close": 12}]
    result = snapshot_facts.project_native_aliases("kline", {"ohlcv": bars})
    bars[0]["close"] = 4
    assert result["kline_daily"] == [{"close": 12}]
