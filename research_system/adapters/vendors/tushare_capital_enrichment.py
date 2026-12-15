"""Public entry point for the TuShare disclosure enrichment."""
from research_system.adapters.tushare.capital_enrichment import enrich_capital_flow

__all__ = ["enrich_capital_flow"]
