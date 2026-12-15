"""Public bindings to the source policy of the pinned UZI distribution."""

from __future__ import annotations

from collections.abc import Callable, Mapping
from contextvars import ContextVar
from typing import Any, cast

from domain_packs.finance_ashare.vendor.uzi_3_9_2 import source_priority

# The worker and adapters must share the ContextVar, including its reset tokens.
SOURCE_DEADLINE = cast(ContextVar[float | None], source_priority._SOURCE_DEADLINE)
bounded_enrichment: Callable[..., Mapping[str, Any]] = (
    source_priority._bounded_enrichment
)
merge_native_missing = source_priority._merge_native_missing
complete_chain_client_concentration: Callable[..., Mapping[str, Any]] = (
    source_priority._complete_chain_client_concentration
)
complete_events_recent_news: Callable[..., Mapping[str, Any]] = (
    source_priority._complete_events_recent_news
)

__all__ = [
    "SOURCE_DEADLINE",
    "bounded_enrichment",
    "complete_chain_client_concentration",
    "complete_events_recent_news",
    "merge_native_missing",
]
