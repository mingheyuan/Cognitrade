"""Public exports for annual peer-comparison facts."""

from research_system.adapters.tushare.global_financials import (
    collect_preferred_global_financials,
    merge_annual_facts,
)

__all__ = ["collect_preferred_global_financials", "merge_annual_facts"]
