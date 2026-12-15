"""Acquire bounded, complete evidence before interpreting absent pledge rows.

A successful empty symbol query is not sufficient. For a past explicit zero,
the latest nonempty market period must also be fetched completely from the same
endpoint; any failed date/page prevents an absence-based conclusion.
"""

from __future__ import annotations

import logging
import os
from collections.abc import Callable, Mapping, Sized
from datetime import date, timedelta
from pathlib import Path
from typing import Literal, Protocol, TypedDict, cast

from research_system.adapters.tushare.client import OfficialClient, market_cache_source
from research_system.adapters.tushare.row_cache import MarketRows, fetch_market_rows
from research_system.adapters.vendors.controller_pledge import (
    apply_pledge_status,
    parse_pledge_day,
)
from research_system.common.numbers import parse_bounded_float

_LOGGER = logging.getLogger(__name__)
STAT_FIELDS = (
    "ts_code,end_date,pledge_count,unrest_pledge,rest_pledge,total_share,pledge_ratio"
)
MAX_STAT_AGE_DAYS = 14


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


class PledgeQuery(Protocol):
    @property
    def errors(self) -> Sized: ...

    def rows(
        self, api: str, *, fields: str, optional: bool, paginate: bool, **params: str
    ) -> PledgeRows: ...


def _pledge_disk_cache_dir() -> Path | None:
    if os.environ.get("PYTEST_CURRENT_TEST"):
        return None
    try:
        from research_system.configuration import Settings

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
    rows = q.rows(
        "pledge_stat", fields=STAT_FIELDS, optional=True, paginate=True, **params
    )
    return rows, "failed" if len(q.errors) > before else "success"


def _query_market_day(q: PledgeQuery, source: str, day_str: str) -> PledgeResult:
    cache_dir = _pledge_disk_cache_dir()
    if cache_dir is None:
        return _query(q, end_date=day_str)
    return fetch_pledge_day(
        cache_dir, source, day_str, lambda: _query(q, end_date=day_str)
    )


class EvidenceQuery(PledgeQuery, Protocol):
    @property
    def target(self) -> date: ...

    @property
    def client(self) -> OfficialClient: ...


class _PledgeInputs(TypedDict):
    ticker: str
    cutoff: date
    detail_query_status: str
    stat_history: PledgeRows
    stat_query_status: str


def _prior_zero(history: PledgeRows, ticker: str, target: date) -> bool:
    # A company-wide *positive* ratio never describes the controller's personal share.
    by_day: dict[date, PledgeRows] = {}
    parse_day: Callable[[object], date | None] = parse_pledge_day
    for row in history:
        if row.get("ts_code") != ticker:
            continue
        day = parse_day(row.get("end_date"))
        if day is not None and day <= target:
            by_day.setdefault(day, []).append(row)
    latest = max(by_day, default=None)
    if latest is None or latest == target:
        return False
    return all(
        parse_bounded_float(row.get(key)) == 0
        for row in by_day[latest]
        for key in ("pledge_count", "unrest_pledge", "rest_pledge")
    )


def _needs_history(data: dict[str, object], detail_status: str) -> bool:
    if detail_status != "success" or not data.get("actual_controller"):
        return False
    coverage = cast(Mapping[str, int] | None, data.get("controller_pledge_coverage"))
    # A partially resolved detail query is not evidence of an empty disclosure.
    return not coverage or not any(
        key in coverage and coverage[key] > 0
        for key in ("detail_visible_row_count", "detail_unresolved_row_count")
    )


def enrich_pledge_status(
    q: EvidenceQuery, ticker: str, data: dict[str, object], *, detail_query_status: str
) -> dict[str, object]:
    """Require a complete intervening market query for an older zero."""
    if data.get("pledge"):
        return data
    arguments: _PledgeInputs = {
        "ticker": ticker,
        "cutoff": q.target,
        "detail_query_status": detail_query_status,
        "stat_history": [],
        "stat_query_status": "not_queried",
    }
    evaluate: Callable[..., dict[str, object]] = apply_pledge_status
    if not _needs_history(data, detail_query_status):
        return evaluate(data, **arguments)
    history, status = _query(q, ts_code=ticker)
    arguments["stat_history"] = history
    arguments["stat_query_status"] = status
    if status != "success" or not _prior_zero(history, ticker, q.target):
        return evaluate(data, **arguments)
    source = market_cache_source(q.client)
    checks: list[dict[str, object]] = []
    evidence: dict[str, object] = {
        "scope": "all_market",
        "source_provider": source,
        "source_endpoint": source,
        "complete": False,
        "date_checks": checks,
    }
    for offset in range(MAX_STAT_AGE_DAYS + 1):
        day = q.target - timedelta(days=offset)
        rows, status = _query_market_day(q, source, day.strftime("%Y%m%d"))
        checks.append(
            {"date": day.isoformat(), "status": status, "row_count": len(rows)}
        )
        if status != "success":
            # Even a complete older day cannot fill a gap in a newer period.
            return evaluate(
                data,
                **arguments,
                market_rows=[],
                market_date=day,
                market_query_status="failed",
                market_evidence=evidence,
            )
        if rows:
            evidence["complete"] = True
            return evaluate(
                data,
                **arguments,
                market_rows=rows,
                market_date=day,
                market_query_status="success",
                market_evidence=evidence,
            )
    return evaluate(
        data,
        **arguments,
        market_rows=[],
        market_date=None,
        market_query_status="success",
        market_evidence=evidence,
    )
