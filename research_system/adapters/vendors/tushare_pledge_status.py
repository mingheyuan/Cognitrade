"""Acquire bounded, complete evidence before interpreting absent pledge rows.

A successful empty symbol query is not sufficient. For a past explicit zero,
the latest nonempty market period must also be fetched completely from the same
endpoint; any failed date/page prevents an absence-based conclusion.
"""

from __future__ import annotations

import logging
import os
from collections.abc import Sized
from datetime import timedelta
from pathlib import Path
from typing import Protocol

from research_system.adapters.tushare.pledge import (
    PledgeResult,
    PledgeRows,
    fetch_pledge_day,
)
from research_system.common.numbers import parse_bounded_float

from .controller_pledge import apply_pledge_status, parse_pledge_day

_LOGGER = logging.getLogger(__name__)
STAT_FIELDS = "ts_code,end_date,pledge_count,unrest_pledge,rest_pledge,total_share,pledge_ratio"
MAX_STAT_AGE_DAYS = 14


class PledgeQuery(Protocol):
    @property
    def errors(self) -> Sized: ...

    def rows(self, api: str, *, fields: str, optional: bool, paginate: bool, **params: str) -> PledgeRows: ...


def _pledge_disk_cache_dir() -> Path | None:
    if os.environ.get("PYTEST_CURRENT_TEST"):
        return None
    try:
        from research_system.runtime.platform.settings import Settings

        root = Path(Settings.from_env().workspace_root) / "cache" / "tushare_pledge"
        root.mkdir(parents=True, exist_ok=True)
    except (ImportError, OSError, ValueError, TypeError) as exc:
        # Cache setup is optional. The source call still determines the observation status.
        _LOGGER.warning("pledge.cache configuration failed type=%s", type(exc).__name__)
    else:
        return root
    return None


def _query(q: PledgeQuery, **params: str) -> PledgeResult:
    before = len(q.errors)
    rows = q.rows("pledge_stat", fields=STAT_FIELDS, optional=True, paginate=True, **params)
    return rows, "failed" if len(q.errors) > before else "success"


def _query_market_day(q: PledgeQuery, source: str, day_str: str) -> PledgeResult:
    cache_dir = _pledge_disk_cache_dir()
    if cache_dir is None:
        return _query(q, end_date=day_str)
    return fetch_pledge_day(cache_dir, source, day_str, lambda: _query(q, end_date=day_str))


def enrich_pledge_status(q, ticker, data, *, detail_query_status):
    """Use the normal/backfill cutoff identically, retaining failed-vs-empty."""
    arguments = {
        "ticker": ticker, "cutoff": q.target, "detail_query_status": detail_query_status,
        "stat_history": [], "stat_query_status": "not_queried",
    }
    if data.get("pledge"):
        return data
    if detail_query_status != "success" or not data.get("actual_controller"):
        return apply_pledge_status(data, **arguments)
    coverage = data.get("controller_pledge_coverage") or {}
    if any(coverage.get(key, 0) > 0 for key in ("detail_visible_row_count", "detail_unresolved_row_count")):
        # A partial/invalid disclosure is unresolved evidence, not an empty
        # query. Do not hide it under a company-statistics zero fallback.
        return apply_pledge_status(data, **arguments)

    history, status = _query(q, ts_code=ticker)
    arguments.update(stat_history=history, stat_query_status=status)
    if status != "success":
        return apply_pledge_status(data, **arguments)
    # Do not substitute company-wide positive percentages for a controller's
    # percentage. A known explicit zero is the prerequisite for this fallback.
    own = [row for row in history if row.get("ts_code") == ticker
           and parse_pledge_day(row.get("end_date")) is not None and parse_pledge_day(row["end_date"]) <= q.target]
    latest_date = max((parse_pledge_day(row["end_date"]) for row in own), default=None)
    latest = [row for row in own if parse_pledge_day(row["end_date"]) == latest_date]
    if not latest or not all(all(parse_bounded_float(row.get(key)) == 0 for key in
            ("pledge_count", "unrest_pledge", "rest_pledge")) for row in latest):
        return apply_pledge_status(data, **arguments)
    if latest_date == q.target:
        return apply_pledge_status(data, **arguments)

    source = str(getattr(q.client, "source_id", "") or "unknown")
    evidence = {"scope": "all_market", "source_provider": source,
                "source_endpoint": source, "complete": False, "date_checks": []}
    for offset in range(MAX_STAT_AGE_DAYS + 1):
        day = q.target - timedelta(days=offset)
        rows, status = _query_market_day(q, source, day.strftime("%Y%m%d"))
        evidence["date_checks"].append({"date": day.isoformat(), "status": status, "row_count": len(rows)})
        if status != "success":
            # Skipping a failed newer period would not establish the latest
            # available statistics, even if an older date happened to succeed.
            return apply_pledge_status(data, **arguments, market_rows=[], market_date=day,
                market_query_status="failed", market_evidence=evidence)
        if not rows:
            continue
        evidence["complete"] = True
        return apply_pledge_status(data, **arguments, market_rows=rows, market_date=day,
            market_query_status="success", market_evidence=evidence)
    return apply_pledge_status(data, **arguments, market_rows=[], market_date=None,
        market_query_status="success", market_evidence=evidence)
