"""Dragon and Tiger List queries with the existing source retry budget."""

from __future__ import annotations

import logging
import time
from pathlib import Path
from typing import Protocol

from research_system.adapters.tushare.client import TushareClientError
from research_system.adapters.tushare.pledge import MarketRows, fetch_market_rows
from research_system.contracts.providers import ProviderError

_LOGGER = logging.getLogger(__name__)


class LhbQuery(Protocol):
    def rows(self, api: str, **params: str) -> MarketRows: ...


def fetch_lhb_rows(q: LhbQuery, api: str, *, retries: int = 0, **params: str) -> tuple[MarketRows, bool]:
    """A failed query cannot establish an empty window."""
    for attempt in range(retries + 1):
        try:
            rows = q.rows(api, **params)
        except (
            OSError,
            TushareClientError,
            ProviderError,
            ValueError,
            TypeError,
            LookupError,
            OverflowError,
            ImportError,
        ) as exc:
            _LOGGER.warning("lhb.query failed type=%s", type(exc).__name__)
            if attempt < retries:
                time.sleep(0.4 * (attempt + 1))
        else:
            return rows, True
    return [], False


def fetch_cached_lhb_rows(
    directory: Path | None, q: LhbQuery, cache_name: str, ttl_seconds: float, api: str, **params: str
) -> tuple[MarketRows, bool]:
    def query() -> tuple[MarketRows, bool]:
        return fetch_lhb_rows(q, api, retries=1, **params)

    if directory is None:
        return query()
    return fetch_market_rows(directory, cache_name, ttl_seconds, query, kind="lhb", success=True)
