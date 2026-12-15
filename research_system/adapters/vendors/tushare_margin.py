"""Public exports for the tushare.margin adapter."""

from research_system.adapters.tushare.margin import (
    API_DOCUMENT,
    DISCLOSURE_RULE,
    GROUP,
    POLICY,
    SHANGHAI,
    collect_margin,
    coverage_base,
    margin_cutoff,
    margin_trend,
    parse_margin_day,
    project_margin,
    select_margin_observation,
)

__all__ = [
    "API_DOCUMENT",
    "DISCLOSURE_RULE",
    "GROUP",
    "POLICY",
    "SHANGHAI",
    "collect_margin",
    "coverage_base",
    "margin_cutoff",
    "margin_trend",
    "parse_margin_day",
    "project_margin",
    "select_margin_observation",
]
