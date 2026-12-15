"""Calendar-year aggregation and FX provenance at the adapter boundary."""

from datetime import date

from research_system.adapters.tushare import fx
from research_system.adapters.vendors import tushare_fx_adapter as legacy


def test_fx_public_entry_points_are_shared() -> None:
    assert legacy.FxRates is fx.FxRates
    assert legacy.collect_preferred_fx_rates is fx.collect_preferred_fx_rates
    assert legacy.select_year_observation is fx.select_year_observation
    assert legacy.fx_window is fx.fx_window


def test_daily_duplicates_count_once_and_conflicts_invalidate_the_year() -> None:
    pair = "EURUSD.FXCM"
    day = date(2025, 12, 31)
    quote = {"trade_date": "2025-12-31", "ts_code": pair, "bid_close": 1, "ask_close": 2}
    bad = {**quote, "bid_close": 3}
    result = fx.select_year_observation([quote, bad, quote], pair, day, day, False)
    assert result is not None
    rate, detail = result
    assert rate == 1.5
    assert detail["observation_count"] == 1
    assert detail["invalid_quote_count"] == 1
    conflict = {**quote, "ask_close": 3}
    assert fx.select_year_observation([quote, conflict], pair, day, day, False) is None


def test_identity_keeps_calendar_year_proofs_separate() -> None:
    rates = fx.collect_preferred_fx_rates("HKD", "HKD", 2, as_of_date=date(2026, 1, 1))
    assert rates == {"2023": 1.0, "2024": 1.0, "2025": 1.0}
    assert rates.metadata["2023"] is not rates.metadata["2024"]
    assert rates.metadata["2025"]["observed_date"] == "2025-12-31"
