from datetime import date
from types import SimpleNamespace

from research_system.strategies.backtesting.instruments import InstrumentResolver
from research_system.strategies.backtesting.market_data_gateway import (
    MarketDataGateway,
    frozen_series_loader,
)

DAY = date(2026, 8, 3)


def test_builtin_gateway_loads_only_frozen_observations() -> None:
    gateway = MarketDataGateway(series_loader=lambda *_: [{"date": "2026-08-03", "close": 2.5}])
    loader = frozen_series_loader(gateway)
    assert loader == gateway.get_frozen_series
    assert loader is not None
    series = loader(
        InstrumentResolver.resolve_stock("688012"), start_date=DAY, end_date=DAY, as_of_date=DAY
    )
    assert series.bars[0]["open"] is None
    assert series.degraded_reasons == ("real_open_missing:2026-08-03",)


def test_injected_gateway_binds_at_call_time_without_using_ordinary_history() -> None:
    def unexpected_live_read() -> None:
        raise AssertionError("ordinary history must not be queried for replay")

    external = SimpleNamespace(get_series=unexpected_live_read)
    assert frozen_series_loader(external) is None
    external.get_frozen_series = None
    assert frozen_series_loader(external) is None
    gateway = MarketDataGateway(series_loader=lambda *_: [])
    external.get_frozen_series = gateway.get_frozen_series
    assert frozen_series_loader(external) == gateway.get_frozen_series
