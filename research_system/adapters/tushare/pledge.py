"""Coordinate market-wide TuShare response files and per-source pledge statistics."""

from __future__ import annotations

import fcntl
import json
import logging
import os
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from datetime import date
from pathlib import Path
from typing import Literal, TextIO, TypeVar

_LOGGER = logging.getLogger(__name__)
MarketRows = list[dict[str, object]]
PledgeRows = MarketRows
CacheKind = Literal["pledge", "lhb"]
Status = TypeVar("Status")
PledgeResult = tuple[PledgeRows, Literal["success", "failed"]]


def _read_rows(path: Path, now: float, ttl: float, kind: CacheKind) -> MarketRows | None:
    try:
        if path.is_file():
            doc = json.loads(path.read_text(encoding="utf-8"))
            if isinstance(doc, dict) and isinstance(doc.get("rows"), list) and "ts" in doc:
                if now - float(doc["ts"]) < ttl:
                    rows: MarketRows = doc["rows"]
                    return rows
            else:
                _LOGGER.warning("%s.cache invalid table", kind)
    except (OSError, TypeError, ValueError, OverflowError, RecursionError) as exc:
        # A malformed cache entry is not evidence of an empty market.
        _LOGGER.warning("%s.cache read failed type=%s", kind, type(exc).__name__)
    return None


def _write_rows(path: Path, rows: MarketRows, kind: CacheKind) -> None:
    try:
        tmp = path.with_suffix(f".{os.getpid()}.tmp")
        tmp.write_text(
            json.dumps({"ts": time.time(), "rows": rows}, ensure_ascii=False, default=str), encoding="utf-8"
        )
        os.replace(tmp, path)
    except (OSError, TypeError, ValueError, OverflowError, RecursionError) as exc:
        # A successful upstream observation is still valid if persistence fails.
        _LOGGER.warning("%s.cache publish failed type=%s", kind, type(exc).__name__)


def _release_lock(lock: TextIO, kind: CacheKind) -> None:
    # Cleanup must not replace a source error with an unlock/close failure.
    try:
        fcntl.flock(lock.fileno(), fcntl.LOCK_UN)
    except (OSError, ValueError) as exc:
        _LOGGER.warning("%s.cache unlock failed type=%s", kind, type(exc).__name__)
    try:
        lock.close()
    except (OSError, ValueError) as exc:
        _LOGGER.warning("%s.cache close failed type=%s", kind, type(exc).__name__)


@contextmanager
def _directory_lock(path: Path, kind: CacheKind) -> Iterator[None]:
    lock = path.open("w", encoding="utf-8")
    try:
        fcntl.flock(lock.fileno(), fcntl.LOCK_EX)
        yield
    finally:
        _release_lock(lock, kind)


def fetch_market_rows(
    directory: Path,
    key: str,
    ttl: float,
    query: Callable[[], tuple[MarketRows, Status]],
    *,
    kind: CacheKind,
    success: Status,
) -> tuple[MarketRows, Status]:
    """Read once per market observation, including successful empty responses."""
    path = directory / f"{key}.json"
    now = time.time()
    hit = _read_rows(path, now, ttl, kind)
    if hit is not None:
        return hit, success
    with _directory_lock(directory / f"{key}.lock", kind):
        # Another symbol may have published this date while we waited for the lock.
        hit = _read_rows(path, now, ttl, kind)
        if hit is not None:
            return hit, success
        rows, status = query()
        # A saturated LHB response does not prove complete coverage.
        if status == success and (kind != "lhb" or len(rows) < 10000):
            _write_rows(path, rows, kind)
        return rows, status


def fetch_pledge_day(
    directory: Path, source: str, day_str: str, query: Callable[[], PledgeResult]
) -> PledgeResult:
    """Share one complete market observation across symbols for this source and day."""
    ttl = 2 * 3600.0 if day_str >= date.today().strftime("%Y%m%d") else 7 * 86400.0
    safe_src = "".join(c if c.isalnum() or c in "_-" else "_" for c in source)[:24]
    key = f"pledge_stat_{safe_src}_{day_str}"
    success: Literal["success", "failed"] = "success"
    return fetch_market_rows(directory, key, ttl, query, kind="pledge", success=success)
