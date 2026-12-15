"""Acquire bounded, complete evidence before interpreting absent pledge rows.

A successful empty symbol query is not sufficient. For a past explicit zero,
the latest nonempty market period must also be fetched completely from the same
endpoint; any failed date/page prevents an absence-based conclusion.
"""
from __future__ import annotations

from datetime import date, timedelta
import fcntl
import json
import os
from pathlib import Path
import time

from .controller_pledge import apply_pledge_status, _day

from research_system.common.numbers import parse_bounded_float


STAT_FIELDS = "ts_code,end_date,pledge_count,unrest_pledge,rest_pledge,total_share,pledge_ratio"
MAX_STAT_AGE_DAYS = 14


def _pledge_disk_cache_dir() -> Path | None:
    if os.environ.get("PYTEST_CURRENT_TEST"):
        return None
    try:
        from research_system.runtime.platform.settings import Settings
        root = Path(Settings.from_env().workspace_root) / "cache" / "tushare_pledge"
        root.mkdir(parents=True, exist_ok=True)
        return root
    except Exception:
        return None


def _query(q, **params):
    before = len(q.errors)
    rows = q.rows("pledge_stat", fields=STAT_FIELDS, optional=True, paginate=True, **params)
    return rows, "failed" if len(q.errors) > before else "success"


def _query_market_day(q, source: str, day_str: str):
    """Share all-market weekly pledge_stat(end_date=...) across concurrent symbols."""
    cache_dir = _pledge_disk_cache_dir()
    if cache_dir is None or not hasattr(q, "client"):
        return _query(q, end_date=day_str)
    today_compact = date.today().strftime("%Y%m%d")
    ttl = 2 * 3600.0 if day_str >= today_compact else 7 * 86400.0
    safe_src = "".join(c if c.isalnum() or c in "_-" else "_" for c in str(source or "tushare"))[:24]
    cache_path = cache_dir / f"pledge_stat_{safe_src}_{day_str}.json"
    lock_path = cache_dir / f"pledge_stat_{safe_src}_{day_str}.lock"
    now = time.time()

    def _try_read():
        try:
            if cache_path.is_file():
                doc = json.loads(cache_path.read_text(encoding="utf-8"))
                if isinstance(doc, dict) and isinstance(doc.get("rows"), list) and (now - float(doc.get("ts", 0))) < ttl:
                    return doc["rows"]
        except Exception:
            pass
        return None

    hit = _try_read()
    if hit is not None:
        return hit, "success"

    lock_fh = None
    try:
        lock_fh = open(lock_path, "w", encoding="utf-8")
        fcntl.flock(lock_fh.fileno(), fcntl.LOCK_EX)
        hit = _try_read()
        if hit is not None:
            return hit, "success"
        rows, status = _query(q, end_date=day_str)
        if status == "success":
            try:
                tmp = cache_path.with_suffix(f".{os.getpid()}.tmp")
                tmp.write_text(json.dumps({"ts": time.time(), "rows": rows}, ensure_ascii=False, default=str), encoding="utf-8")
                os.replace(tmp, cache_path)
            except Exception:
                pass
        return rows, status
    finally:
        if lock_fh is not None:
            try:
                fcntl.flock(lock_fh.fileno(), fcntl.LOCK_UN)
            except Exception:
                pass
            try:
                lock_fh.close()
            except Exception:
                pass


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
           and _day(row.get("end_date")) is not None and _day(row["end_date"]) <= q.target]
    latest_date = max((_day(row["end_date"]) for row in own), default=None)
    latest = [row for row in own if _day(row["end_date"]) == latest_date]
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
