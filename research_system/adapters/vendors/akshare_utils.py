"""AKShare entry points shared by snapshot and disclosure adapters."""

from research_system.adapters.akshare.client import (
    call_with_retry,
    initialize_akshare_js_runtime,
)
from research_system.adapters.akshare.mapping import (
    coerce_numeric,
    normalize_ashare_symbol,
    normalize_value,
)

__all__ = [
    "call_with_retry",
    "coerce_numeric",
    "initialize_akshare_js_runtime",
    "normalize_ashare_symbol",
    "normalize_value",
]
