"""Dragon and Tiger List queries with the existing source retry budget."""

from __future__ import annotations

import logging
import os
import time
from dataclasses import dataclass, field
from datetime import date, timedelta
from pathlib import Path
from typing import Protocol, TypedDict, Unpack, cast

from research_system.adapters.tushare.client import create_tushare_client
from research_system.adapters.tushare.mapping import tushare_code
from research_system.adapters.tushare.queries import QUERY_ERRORS
from research_system.adapters.tushare.row_cache import MarketRows, fetch_market_rows
from research_system.adapters.vendors.lhb_semantics import classify_lhb
from research_system.common.numbers import to_float
from research_system.common.timeutil import parse_date_prefix as compact_date
from research_system.common.timeutil import parse_date_prefix_iso

_LOGGER = logging.getLogger(__name__)


class _ListingParams(TypedDict, total=False):
    exchange: str
    start_date: str
    end_date: str
    ts_code: str
    trade_date: str


class LhbQuery(Protocol):
    def rows(self, api: str, **params: Unpack[_ListingParams]) -> MarketRows: ...


def fetch_lhb_rows(
    q: LhbQuery, api: str, *, retries: int = 0, **params: Unpack[_ListingParams]
) -> tuple[MarketRows, bool]:
    """A failed query cannot establish an empty window."""
    for attempt in range(retries + 1):
        try:
            rows = q.rows(api, **params)
        except QUERY_ERRORS as exc:
            _LOGGER.warning("lhb.query failed type=%s", type(exc).__name__)
            if attempt < retries:
                time.sleep(0.4 * (attempt + 1))
        else:
            return rows, True
    return [], False


def fetch_cached_lhb_rows(
    directory: Path | None,
    q: LhbQuery,
    cache_name: str,
    ttl_seconds: float,
    api: str,
    **params: Unpack[_ListingParams],
) -> tuple[MarketRows, bool]:
    def query() -> tuple[MarketRows, bool]:
        return fetch_lhb_rows(q, api, retries=1, **params)

    if directory is None:
        return query()
    return fetch_market_rows(
        directory, cache_name, ttl_seconds, query, kind="lhb", success=True
    )


class DailyQueries(LhbQuery, Protocol):
    target: date


@dataclass(frozen=True)
class ListingWindow:
    start: date
    end: date
    dates: list[str]
    calendar_complete: bool


@dataclass
class DailyListings:
    statistics: MarketRows = field(default_factory=list)
    raw_seats: MarketRows = field(default_factory=list)
    completed: list[str] = field(default_factory=list)
    seat_completed: list[str] = field(default_factory=list)


def _lhb_disk_cache_dir() -> Path | None:
    if os.environ.get("PYTEST_CURRENT_TEST"):
        return None
    try:
        from research_system.configuration import Settings

        root = Path(Settings.from_env().workspace_root) / "cache" / "tushare_lhb"
        root.mkdir(parents=True, exist_ok=True)
    except (ImportError, OSError, ValueError, TypeError) as exc:
        _LOGGER.warning("lhb.cache configuration failed type=%s", type(exc).__name__)
    else:
        return root
    return None


def _listing_window(
    q: DailyQueries, code: str, use_market_cache: bool
) -> ListingWindow:
    # Thirty calendar dates, including the requested as-of date.
    start = q.target - timedelta(days=29)
    end = q.target.strftime("%Y%m%d")
    first = start.strftime("%Y%m%d")
    expected = {(start + timedelta(days=i)).strftime("%Y%m%d") for i in range(30)}
    exchange = "SZSE" if code.endswith(".SZ") else "SSE"
    if use_market_cache:
        calendar, calendar_ok = fetch_cached_lhb_rows(
            _lhb_disk_cache_dir(),
            q,
            f"cal_{exchange}_{first}_{end}",
            24 * 3600.0,
            "trade_cal",
            exchange=exchange,
            start_date=first,
            end_date=end,
        )
    else:
        calendar, calendar_ok = fetch_lhb_rows(
            q,
            "trade_cal",
            exchange=exchange,
            start_date=first,
            end_date=end,
        )
    observed: set[str] = set()
    opened: set[str] = set()
    for row in calendar:
        day = compact_date(row.get("cal_date"))
        flag = str(row.get("is_open"))
        if day in expected and flag in ("0", "1", "0.0", "1.0"):
            observed.add(day)
            if flag in ("1", "1.0"):
                opened.add(day)
    return ListingWindow(
        start,
        q.target,
        sorted(opened, reverse=True),
        calendar_ok and observed == expected,
    )


def _daily_listings(
    q: DailyQueries, code: str, dates: list[str], use_market_cache: bool
) -> DailyListings:
    results = DailyListings()
    today_compact = date.today().strftime("%Y%m%d")
    for day in dates:
        if use_market_cache:
            # top_list(trade_date=day) returns all listed stocks for that day (~50-150 rows).
            # Caching market-wide by trade_date cuts 10-stock fund queries from 200 -> 20 calls.
            ttl = 2 * 3600.0 if day >= today_compact else 7 * 86400.0
            rows, success = fetch_cached_lhb_rows(
                _lhb_disk_cache_dir(),
                q,
                f"top_list_{day}",
                ttl,
                "top_list",
                trade_date=day,
            )
        else:
            rows, success = fetch_lhb_rows(q, "top_list", ts_code=code, trade_date=day)
        # Neither start_date/end_date nor an unbounded fallback is supported by
        # top_list. Only successful bounded calls can prove an empty window.
        if not success or len(rows) >= 10000:
            continue
        results.completed.append(day)
        rows = [
            {**r, "trade_date": day}
            for r in rows
            if r.get("ts_code") == code and compact_date(r.get("trade_date")) == day
        ]
        results.statistics.extend(rows)
        if rows:
            seats, seats_ok = fetch_lhb_rows(
                q,
                "top_inst",
                retries=1 if use_market_cache else 0,
                ts_code=code,
                trade_date=day,
            )
            if seats_ok and len(seats) < 10000:
                results.seat_completed.append(day)
                results.raw_seats.extend(
                    r
                    for r in seats
                    if r.get("ts_code") == code
                    and compact_date(r.get("trade_date")) == day
                )
    return results


def _normalize_seats(raw_seats: MarketRows) -> MarketRows:
    seats: MarketRows = []
    for row in raw_seats:
        name = str(row.get("exalter") or "").strip()
        if not name:
            continue
        day = compact_date(row["trade_date"])
        buy, sell = to_float(row.get("buy")), to_float(row.get("sell"))
        value: dict[str, object] = {
            **row,
            "营业部名称": name,
            "上榜日": parse_date_prefix_iso(day),
            "source_interface": "top_inst",
            "amount_unit": "CNY",
        }
        if buy is not None:
            value["买入金额"] = buy
        if sell is not None:
            value["卖出金额"] = sell
        side = str(row.get("side", ""))
        value["side"] = side
        value["榜单类型"] = {"0": "买入", "1": "卖出"}.get(side, "未知")
        seats.append(value)
    seats.sort(key=lambda r: str(r["上榜日"]), reverse=True)
    return seats


def collect_lhb(q: DailyQueries, code: str) -> dict[str, object]:
    """External row-only query plugins do not support market-wide caches."""
    use_market_cache = hasattr(q, "client") and _lhb_disk_cache_dir() is not None
    return _collect_window(q, code, use_market_cache)


def _collect_window(
    q: DailyQueries, code: str, use_market_cache: bool
) -> dict[str, object]:
    window = _listing_window(q, code, use_market_cache)
    daily = _daily_listings(q, code, window.dates, use_market_cache)
    first, end = window.start.strftime("%Y%m%d"), window.end.strftime("%Y%m%d")
    hot, hot_ok = fetch_lhb_rows(
        q, "hm_detail", ts_code=code, start_date=first, end_date=end
    )
    # The documented response cap is 2,000. Saturation does not prove coverage.
    hot_complete = hot_ok and len(hot) < 2000
    hot = [
        r
        for r in hot
        if r.get("ts_code") == code
        and first <= compact_date(r.get("trade_date")) <= end
    ]
    return _window_result(window, daily, hot, hot_complete)


def _window_result(
    window: ListingWindow, daily: DailyListings, hot: MarketRows, hot_complete: bool
) -> dict[str, object]:
    dates = window.dates
    statistics = daily.statistics
    daily_complete = window.calendar_complete and set(daily.completed) == set(dates)
    # Today can still be unpublished if today is an active trading day.
    # On weekends/holidays the latest open trading day is strictly before today.
    latest_open_complete = (window.end < date.today()) or (
        bool(dates) and dates[0] < date.today().strftime("%Y%m%d")
    )
    verified_empty = (
        daily_complete and latest_open_complete and not statistics and not hot
    )
    if not statistics and not daily.raw_seats and not hot and not verified_empty:
        raise ValueError("LHB window could not be verified")

    statistics.sort(key=lambda r: str(r.get("trade_date")), reverse=True)
    seats = _normalize_seats(daily.raw_seats)
    listing_dates = {str(r["trade_date"]) for r in statistics}
    both_sides = all(
        {r["side"] for r in seats if compact_date(r["上榜日"]) == day} == {"0", "1"}
        for day in listing_dates
    )
    seats_complete = verified_empty or (
        set(daily.seat_completed) == listing_dates and both_sides and bool(seats)
    )
    classification = classify_lhb(seats, complete=daily_complete and seats_complete)
    result: dict[str, object] = {
        "observation_status": "verified_empty"
        if verified_empty
        else "verified_non_empty"
        if daily_complete and seats_complete
        else "partial_non_empty",
        "observation_window_days": 30,
        "lhb_query_coverage": {
            "start": window.start.isoformat(),
            "end": window.end.isoformat(),
            "calendar_complete": window.calendar_complete,
            "listing_queries_complete": daily_complete,
            "queried_trade_dates": daily.completed,
            "expected_trade_dates": dates,
            "seat_queries_complete": seats_complete,
            "hm_detail_complete": hot_complete,
            "overlapping_seat_amounts": classification["lhb_amount_status"].get(
                "reason"
            )
            == "overlapping_listing_periods",
            "seat_selection": "buy_and_sell",
            "result_count": len(seats),
            "missing_reason": None
            if daily_complete
            else "calendar_or_daily_query_incomplete",
        },
    }
    _add_statistics(result, statistics, len(listing_dates))
    _add_evidence(
        result,
        seats,
        daily_complete,
        len(listing_dates),
        classification,
        hot,
        verified_empty,
    )
    return result


def _add_statistics(
    result: dict[str, object], statistics: MarketRows, day_count: int
) -> None:
    if statistics:
        result.update(
            lhb_statistics=statistics,
            latest_lhb_date=statistics[0]["trade_date"],
            lhb_listing_days_30d=day_count,
        )
        # Multiple listing reasons can have overlapping windows. Preserve each
        # reason instead of incorrectly summing them into one headline amount.
        latest = [
            r for r in statistics if r["trade_date"] == statistics[0]["trade_date"]
        ]
        totals = {(to_float(r.get("l_buy")), to_float(r.get("l_sell"))) for r in latest}
        if len(totals) == 1:
            buy, sell = next(iter(totals))
            if buy is not None:
                result["buy_top_total"] = buy
            if sell is not None:
                result["sell_top_total"] = sell


def _add_evidence(
    result: dict[str, object],
    seats: MarketRows,
    daily_complete: bool,
    day_count: int,
    classification: dict[str, object],
    hot: MarketRows,
    verified_empty: bool,
) -> None:
    provenance: dict[str, dict[str, object]] = {}
    if seats:
        result.update(
            lhb_records=seats,
            buy_detail=[r for r in seats if r["side"] == "0"],
            sell_detail=[r for r in seats if r["side"] == "1"],
        )
        provenance["lhb_records"] = {
            "origin": "direct",
            "source_interface": "top_inst",
            "source_fields": ["exalter", "buy", "sell", "trade_date"],
            "observed_date": seats[0]["上榜日"],
            "coverage_scope": "observed_seats_in_30_calendar_days",
        }
    if daily_complete:
        result.update(
            lhb_count_30d=day_count,
            lhb_count_basis="distinct_listing_dates",
            lhb_listing_days_30d=day_count,
        )
        provenance["lhb_count_30d"] = {
            "origin": "derived",
            "source_interface": "top_list",
            "method": "count_distinct_trade_dates",
            "source_fields": ["trade_date"],
            "coverage_scope": "30_calendar_dates_including_as_of_date",
        }
    result.update(classification)
    # Keep provider labels as evidence only, never use '深股通专用' as a nickname.
    result["hm_detail_evidence"] = hot
    provenance.update(
        {
            key: {
                "origin": "derived",
                "source_interface": "top_inst",
                "method": "native_uzi_seat_keywords"
                if key == "matched_youzi"
                else "institutional_and_matched_youzi_only",
                "source_fields": ["exalter", "buy", "sell", "side", "reason"],
            }
            for key in ("matched_youzi", "inst_vs_youzi", "unclassified_funds")
            if key in result
        }
    )
    if verified_empty:
        result.update(
            lhb_statistics=[],
            lhb_records=[],
            lhb_count_30d=0,
            lhb_listing_days_30d=0,
            buy_detail=[],
            sell_detail=[],
            matched_youzi=[],
            matched_youzi_detail={},
        )
    if provenance:
        result["_field_provenance"] = provenance


class TuShareLHBAdapter:
    vendor_name = "tushare"

    def __init__(
        self,
        token: str,
        *,
        endpoint: str | None = None,
        timeout: float = 15.0,
        source_id: str = "tushare",
    ) -> None:
        self.token = str(token or "").strip()
        self.endpoint = endpoint
        self.timeout = timeout
        self.source_id = source_id

    def get_lhb_snapshot(
        self, *, symbol: str, as_of_date: date | None = None
    ) -> dict[str, object]:
        from research_system.adapters.tushare.session import DimensionQueries

        pro = create_tushare_client(
            self.token,
            endpoint=self.endpoint,
            timeout=self.timeout,
            source_id=self.source_id,
        )
        queries = DimensionQueries(pro, as_of_date or date.today())
        # A complete daily window needs calendar, listings, seats and hot money queries.
        queries.deadline = max(queries.deadline, time.monotonic() + 55.0)
        data = _collect_window(
            queries, tushare_code(symbol), _lhb_disk_cache_dir() is not None
        )
        coverage = cast(dict[str, object], data["lhb_query_coverage"])
        if (
            data.get("observation_status") == "partial_non_empty"
            or coverage["seat_queries_complete"] is not True
            or "inst_vs_youzi" not in data
        ):
            # Both direct skills and the native priority wrapper must fall
            # through on a partial window, not merge its seats with a later
            # provider's coverage/count. collect_lhb retains partial evidence
            # for diagnostics and direct interface verification.
            raise ValueError("LHB daily query coverage is incomplete")
        return {"symbol": symbol, **data}
