"""Public exports for dated TuShare text and macro evidence."""

from research_system.adapters.tushare import text
from research_system.adapters.tushare.text import (
    collect_text_dimension,
    extract_text_context,
    fetch_bounded_rows,
)

collect_macro_evidence = text.collect_macro_evidence

__all__ = [
    "collect_text_dimension",
    "extract_text_context",
    "fetch_bounded_rows",
]
