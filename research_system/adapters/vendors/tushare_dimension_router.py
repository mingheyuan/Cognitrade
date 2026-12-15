"""Public TuShare entry points used by native dimension collection."""

from research_system.adapters.tushare import observations
from research_system.adapters.tushare.capital_flow import collect_capital_flow
from research_system.adapters.tushare.observations import (
    compact_date,
    merge_dimension_fields,
    select_visible_rows,
)
from research_system.adapters.tushare.ownership import (
    collect_fund_holders,
    collect_governance,
)
from research_system.adapters.tushare.router import (
    SUPPORTED_DIMENSIONS,
    collect_preferred_dimension,
)
from research_system.adapters.tushare.session import DimensionQueries
from research_system.adapters.tushare.snapshots import collect_industry

has_data = observations.has_data

__all__ = [
    "SUPPORTED_DIMENSIONS",
    "DimensionQueries",
    "collect_capital_flow",
    "collect_fund_holders",
    "collect_governance",
    "collect_industry",
    "collect_preferred_dimension",
    "compact_date",
    "merge_dimension_fields",
    "select_visible_rows",
]
