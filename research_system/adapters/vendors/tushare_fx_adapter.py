"""Calendar-year rates and metadata exported by the TuShare adapter."""

from research_system.adapters.tushare.fx import (
    FxRates,
    collect_preferred_fx_rates,
    currencies,
    fx_window,
    select_year_observation,
)

__all__ = ["FxRates", "collect_preferred_fx_rates", "currencies", "fx_window", "select_year_observation"]
