"""Select the source, date key and lifetime for market-wide pledge statistics."""

from __future__ import annotations

from collections.abc import Callable
from datetime import date
from pathlib import Path
from typing import Literal

from research_system.adapters.tushare.row_cache import MarketRows, fetch_market_rows

PledgeRows = MarketRows
PledgeResult = tuple[PledgeRows, Literal["success", "failed"]]


def fetch_pledge_day(
    directory: Path, source: str, day_str: str, query: Callable[[], PledgeResult]
) -> PledgeResult:
    """Share one complete market observation across symbols for this source and day."""
    ttl = 2 * 3600.0 if day_str >= date.today().strftime("%Y%m%d") else 7 * 86400.0
    safe_src = "".join(c if c.isalnum() or c in "_-" else "_" for c in source)[:24]
    key = f"pledge_stat_{safe_src}_{day_str}"
    success: Literal["success", "failed"] = "success"
    return fetch_market_rows(directory, key, ttl, query, kind="pledge", success=success)
