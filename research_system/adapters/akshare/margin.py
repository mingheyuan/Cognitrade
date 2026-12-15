"""Exchange daily margin detail, filtered to one stock before building a series."""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor, wait
from datetime import date, datetime, time, timedelta
from functools import lru_cache
from itertools import pairwise
from types import SimpleNamespace
from typing import NotRequired, TypedDict, cast
from zipfile import BadZipFile

import akshare as ak
import requests

from research_system.adapters.akshare.queries import TABLE_ERRORS, record_table_failure
from research_system.adapters.tushare.mapping import frame_records, tushare_code
from research_system.adapters.tushare.margin import (
    SHANGHAI,
    coverage_base,
    margin_cutoff,
    parse_margin_day,
    project_margin,
)
from research_system.adapters.vendors.uzi_request_timeout import (
    remaining_request_budget,
    uzi_request_timeout_scope,
)
from research_system.common.numbers import to_nonnegative_float
from research_system.common.symbols import parse_margin_code

DOCUMENT = "https://akshare.akfamily.xyz/data/stock/stock.html"
FIELDS = {
    "融资余额": "rzye",
    "融资买入额": "rzmre",
    "融资偿还额": "rzche",
    "融券余量": "rqyl",
    "融券卖出量": "rqmcl",
    "融券偿还量": "rqchl",
    "融券余额": "rqye",
    "融资融券余额": "rzrqye",
}


class _DailyRecord(TypedDict):
    ts_code: str
    trade_date: str
    rzye: float
    raw_source_fields: dict[str, object]


class _Audit(TypedDict):
    trade_date: str
    status: str
    market_rows: NotRequired[int]
    matched_rows: NotRequired[int]
    rejected_target_rows: NotRequired[int]
    error_type: NotRequired[str]


@lru_cache(maxsize=2)
def _calendar(refresh_day: date) -> tuple[date, ...]:
    # Refresh daily; never assume that weekdays are exchange sessions.
    rows = frame_records(ak.tool_trade_date_hist_sina())
    return tuple(
        sorted(
            {
                day
                for row in rows
                if (day := parse_margin_day(row.get("trade_date"))) is not None
            }
        )
    )


def _daily(api: str, day: date, ticker: str) -> tuple[list[_DailyRecord], _Audit]:
    """At most one retry for transport errors; TLS verification stays enabled."""
    # AKShare exposes SSE and SZSE daily reports as separate SDK functions.
    for attempt in range(2):
        try:
            records = frame_records(getattr(ak, api)(date=day.strftime("%Y%m%d")))
            break
        except requests.RequestException:
            if attempt or (remaining_request_budget() or 0) < 2:
                raise
    matches: list[_DailyRecord] = []
    rejected = 0
    for row in records:
        if (
            parse_margin_code(row.get("证券代码", row.get("标的证券代码")))
            != ticker[:6]
        ):
            continue
        # SSE supplies its own observation date; SZSE's daily XLSX uses the
        # requested date. Retain that distinction instead of inventing a date column.
        supplied = row.get("信用交易日期")
        if supplied is not None and parse_margin_day(supplied) != day:
            rejected += 1
            continue
        mapped: dict[str, object] = {
            "ts_code": ticker,
            "trade_date": day.strftime("%Y%m%d"),
            "name": row.get("证券简称", row.get("标的证券简称")),
            "trade_date_basis": "source_date"
            if supplied is not None
            else "requested_daily_exchange_report",
            "source_interface": api,
            "raw_source_fields": row,
        }
        for source, dest in FIELDS.items():
            value = row.get(source)
            if isinstance(value, str):
                value = value.replace(",", "").strip()
            number = to_nonnegative_float(value)
            if number is not None:
                mapped[dest] = number
        if "rzye" not in mapped:
            rejected += 1
            continue
        matches.append(cast(_DailyRecord, mapped))
    return matches, {
        "trade_date": day.isoformat(),
        "status": "observed" if matches else "target_not_observed",
        "market_rows": len(records),
        "matched_rows": len(matches),
        "rejected_target_rows": rejected,
    }


def _window(
    target: date, cutoff: datetime
) -> tuple[list[dict[str, object]], list[date]]:
    sessions = _calendar(datetime.now(SHANGHAI).date())
    start = target - timedelta(days=60)
    if not sessions or sessions[0] > start or sessions[-1] < target:
        raise ValueError("calendar does not cover requested window")
    opened = set(sessions)
    calendar: list[dict[str, object]] = [
        {
            "cal_date": (d := start + timedelta(days=i)).strftime("%Y%m%d"),
            "is_open": int(d in opened),
        }
        for i in range(61)
    ]
    eligible = [
        d
        for d, following in pairwise(sessions)
        if start <= d <= target
        and datetime.combine(following, time(9, 30), SHANGHAI) <= cutoff
    ][-20:]
    return calendar, eligible


def _collect_days(
    api: str, eligible: list[date], ticker: str
) -> tuple[list[_DailyRecord], list[_Audit]]:
    rows: list[_DailyRecord] = []
    attempts: list[_Audit] = []
    executor = ThreadPoolExecutor(max_workers=3, thread_name_prefix="exchange-margin")
    futures = {
        executor.submit(_daily, api, day, ticker): day for day in reversed(eligible)
    }
    try:
        done, pending = wait(
            futures, timeout=max(0, (remaining_request_budget() or 0) - 0.3)
        )
        for future in done:
            try:
                data, detail = future.result()
                rows.extend(data)
                attempts.append(detail)
            except (*TABLE_ERRORS, BadZipFile) as exc:
                record_table_failure("daily_margin", exc)
                attempts.append(
                    {
                        "trade_date": futures[future].isoformat(),
                        "status": "request_failed",
                        "error_type": type(exc).__name__,
                    }
                )
        for future in pending:
            future.cancel()
            attempts.append(
                {
                    "trade_date": futures[future].isoformat(),
                    "status": "deadline_exceeded",
                }
            )
    finally:
        executor.shutdown(wait=False, cancel_futures=True)
    return rows, attempts


class AkShareMarginAdapter:
    vendor_name = "akshare"

    def get_capital_flow_snapshot(
        self,
        *,
        symbol: str,
        as_of_date: date | None = None,
        cutoff_at: datetime | None = None,
    ) -> dict[str, object]:
        ticker = tushare_code(symbol)
        target = as_of_date or datetime.now(SHANGHAI).date()
        cutoff = margin_cutoff(SimpleNamespace(target=target, cutoff_at=cutoff_at))
        base = coverage_base(cutoff, DOCUMENT)
        if not ticker.endswith((".SZ", ".SH")):
            return {
                "availability": "no_data",
                "margin_coverage": {**base, "status": "market_not_supported"},
            }
        api = (
            "stock_margin_detail_szse"
            if ticker.endswith(".SZ")
            else "stock_margin_detail_sse"
        )
        with uzi_request_timeout_scope(timeout_seconds=8, total_timeout_seconds=43):
            try:
                calendar, eligible = _window(target, cutoff)
            except TABLE_ERRORS as exc:
                record_table_failure("disclosure_calendar", exc)
                return {
                    "availability": "no_data",
                    "margin_coverage": {
                        **base,
                        "status": "disclosure_calendar_unverified",
                        "error_type": type(exc).__name__,
                    },
                }
            rows, attempts = _collect_days(api, eligible, ticker)
        fields = {name for row in rows for name in row["raw_source_fields"]}
        result = project_margin(
            rows,
            ticker,
            target,
            cutoff,
            calendar,
            source_interface=api,
            api_document=DOCUMENT,
            source_fields=sorted(fields),
        )
        coverage = cast(dict[str, object], result["margin_coverage"])
        recent = cast(list[object] | None, result.get("margin_recent"))
        coverage.update(
            calendar_source="akshare.tool_trade_date_hist_sina",
            source_interface=api,
            requested_dates=[d.isoformat() for d in eligible],
            daily_queries=sorted(attempts, key=lambda x: x["trade_date"]),
            sequence_complete=bool(eligible)
            and recent is not None
            and len(recent) == len(eligible),
            omitted_source_fields=[
                name
                for name in FIELDS
                if not rows or name not in rows[0]["raw_source_fields"]
            ],
        )
        if not recent:
            result["availability"] = "no_data"
        return result
