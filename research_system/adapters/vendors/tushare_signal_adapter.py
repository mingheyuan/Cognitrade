from __future__ import annotations

from datetime import date, datetime, timedelta
import fcntl
import json
import os
from pathlib import Path
import time
from zoneinfo import ZoneInfo
from typing import Any

from research_system.adapters.vendors.tushare_client import create_tushare_client

from research_system.adapters.vendors.tushare_utils import tushare_code
from research_system.adapters.vendors.lhb_semantics import classify_lhb

from research_system.common.numbers import to_float
from research_system.common.timeutil import parse_date_prefix_iso


class TuShareCapitalFlowAdapter:
    vendor_name = "tushare"

    def __init__(self, token: str, *, endpoint: str | None = None, timeout: float = 15.0, source_id: str = "tushare") -> None:
        self.token = str(token or "").strip()
        self.endpoint = endpoint
        self.timeout = timeout
        self.source_id = source_id

    def get_capital_flow_snapshot(
        self, *, symbol: str, as_of_date: date | None = None, cutoff_at: datetime | None = None,
        query_budget_seconds: float | None = None,
        institutional_budget_seconds: float | None = None,
    ) -> dict[str, Any]:
        pro = create_tushare_client(self.token, endpoint=self.endpoint, timeout=self.timeout, source_id=self.source_id)
        target = as_of_date or datetime.now(ZoneInfo("Asia/Shanghai")).date()
        from research_system.adapters.vendors.tushare_dimension_router import _Queries, _capital_flow
        queries = _Queries(pro, target)
        if query_budget_seconds is not None:
            from time import monotonic
            queries.deadline = min(queries.deadline, monotonic() + query_budget_seconds)
        queries.cutoff_at = cutoff_at
        from .institutional_query_budget import INSTITUTIONAL_BUDGETS
        queries.institutional_budget_seconds = (institutional_budget_seconds if institutional_budget_seconds is not None
            else INSTITUTIONAL_BUDGETS.get(self.source_id, 45.0))
        data = _capital_flow(queries, tushare_code(symbol))
        if not data:
            return {"availability": "no_data", "capital_flow_coverage": {
                "institutional_history": getattr(queries, "institutional_coverage", {})}}
        return {
            "symbol": symbol, **data,
            "main_flow_rank": None,
            "main_flow_rank_status": "not_provided_by_tushare_moneyflow",
        }



def _lhb_read(q, api, *, retries: int = 0, **params):
    """Keep a successful empty response distinct from a failed query."""
    for attempt in range(retries + 1):
        try:
            return q.rows(api, **params), True
        except Exception:
            if attempt < retries:
                time.sleep(0.4 * (attempt + 1))
                continue
            # _Queries records the sanitized API error; no credentials are retained.
            return [], False


def _lhb_disk_cache_dir() -> Path | None:
    if os.environ.get("PYTEST_CURRENT_TEST"):
        return None
    try:
        from research_system.runtime.platform.settings import Settings
        root = Path(Settings.from_env().workspace_root) / "cache" / "tushare_lhb"
        root.mkdir(parents=True, exist_ok=True)
        return root
    except Exception:
        return None


def _lhb_cached_rows(q, cache_name: str, ttl_seconds: float, api: str, *, retries: int = 1, **params):
    """Share immutable/daily market-wide LHB TuShare responses across concurrent symbols."""
    cache_dir = _lhb_disk_cache_dir()
    if cache_dir is None or not hasattr(q, "client"):
        return _lhb_read(q, api, retries=retries, **params)
    cache_path = cache_dir / f"{cache_name}.json"
    lock_path = cache_dir / f"{cache_name}.lock"
    now = time.time()

    def _try_read():
        try:
            if cache_path.is_file():
                doc = json.loads(cache_path.read_text(encoding="utf-8"))
                if isinstance(doc, dict) and isinstance(doc.get("rows"), list) and (now - float(doc.get("ts", 0))) < ttl_seconds:
                    return doc["rows"]
        except Exception:
            pass
        return None

    hit = _try_read()
    if hit is not None:
        return hit, True

    lock_fh = None
    try:
        lock_fh = open(lock_path, "w", encoding="utf-8")
        fcntl.flock(lock_fh.fileno(), fcntl.LOCK_EX)
        hit = _try_read()
        if hit is not None:
            return hit, True
        rows, ok = _lhb_read(q, api, retries=retries, **params)
        if ok and len(rows) < 10000:
            try:
                tmp = cache_path.with_suffix(f".{os.getpid()}.tmp")
                tmp.write_text(json.dumps({"ts": time.time(), "rows": rows}, ensure_ascii=False, default=str), encoding="utf-8")
                os.replace(tmp, cache_path)
            except Exception:
                pass
        return rows, ok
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


def collect_lhb(q, code: str) -> dict[str, Any]:
    """Use the documented daily LHB interfaces, with verifiable window coverage."""
    from .tushare_dimension_router import _compact_date

    # Thirty calendar dates, including the requested as-of date.
    start = q.target - timedelta(days=29)
    end = q.target.strftime("%Y%m%d")
    first = start.strftime("%Y%m%d")
    expected = {(start + timedelta(days=i)).strftime("%Y%m%d") for i in range(30)}
    exchange = "SZSE" if code.endswith(".SZ") else "SSE"
    use_market_cache = hasattr(q, "client") and _lhb_disk_cache_dir() is not None
    if use_market_cache:
        calendar, calendar_ok = _lhb_cached_rows(
            q, f"cal_{exchange}_{first}_{end}", 24 * 3600.0,
            "trade_cal", exchange=exchange, start_date=first, end_date=end,
        )
    else:
        calendar, calendar_ok = _lhb_read(
            q, "trade_cal", exchange=exchange, start_date=first, end_date=end,
        )
    calendar = [r for r in calendar if _compact_date(r.get("cal_date")) in expected
                and str(r.get("is_open")) in ("0", "1", "0.0", "1.0")]
    calendar_complete = calendar_ok and {_compact_date(r["cal_date"]) for r in calendar} == expected
    dates = sorted({_compact_date(r["cal_date"]) for r in calendar
                    if str(r["is_open"]) in ("1", "1.0")}, reverse=True)
    today_compact = date.today().strftime("%Y%m%d")
    statistics, raw_seats, completed, seat_completed = [], [], [], []
    for day in dates:
        if use_market_cache:
            # top_list(trade_date=day) returns all listed stocks for that day (~50-150 rows).
            # Caching market-wide by trade_date cuts 10-stock fund queries from 200 -> 20 calls.
            ttl = 2 * 3600.0 if day >= today_compact else 7 * 86400.0
            rows, success = _lhb_cached_rows(q, f"top_list_{day}", ttl, "top_list", trade_date=day)
        else:
            rows, success = _lhb_read(q, "top_list", ts_code=code, trade_date=day)
        # Neither start_date/end_date nor an unbounded fallback is supported by
        # top_list. Only successful bounded calls can prove an empty window.
        if not success or len(rows) >= 10000:
            continue
        completed.append(day)
        rows = [{**r, "trade_date": day} for r in rows if r.get("ts_code") == code
                and _compact_date(r.get("trade_date")) == day]
        statistics.extend(rows)
        if rows:
            seats, seats_ok = _lhb_read(q, "top_inst", retries=1 if use_market_cache else 0, ts_code=code, trade_date=day)
            if seats_ok and len(seats) < 10000:
                seat_completed.append(day)
                raw_seats.extend(r for r in seats if r.get("ts_code") == code
                                 and _compact_date(r.get("trade_date")) == day)
    hot, hot_ok = _lhb_read(q, "hm_detail", ts_code=code, start_date=first, end_date=end)
    # The documented response cap is 2,000. Saturation does not prove coverage.
    hot_complete = hot_ok and len(hot) < 2000
    hot = [r for r in hot if r.get("ts_code") == code
           and first <= _compact_date(r.get("trade_date")) <= end]
    daily_complete = calendar_complete and set(completed) == set(dates)
    # Today can still be unpublished if today is an active trading day.
    # On weekends/holidays the latest open trading day is strictly before today.
    latest_open_complete = (q.target < date.today()) or (
        bool(dates) and dates[0] < date.today().strftime("%Y%m%d")
    )
    verified_empty = daily_complete and latest_open_complete and not statistics and not hot
    if not statistics and not raw_seats and not hot and not verified_empty:
        raise ValueError("LHB window could not be verified")

    statistics.sort(key=lambda r: str(r.get("trade_date")), reverse=True)
    seats = []
    for row in raw_seats:
        name = str(row.get("exalter") or "").strip()
        if not name:
            continue
        day = _compact_date(row["trade_date"])
        buy, sell = to_float(row.get("buy")), to_float(row.get("sell"))
        value = {**row, "营业部名称": name, "上榜日": parse_date_prefix_iso(day),
                 "source_interface": "top_inst", "amount_unit": "CNY"}
        if buy is not None:
            value["买入金额"] = buy
        if sell is not None:
            value["卖出金额"] = sell
        value["side"] = str(row.get("side", ""))
        value["榜单类型"] = {"0": "买入", "1": "卖出"}.get(value["side"], "未知")
        seats.append(value)
    seats.sort(key=lambda r: r["上榜日"], reverse=True)
    listing_dates = {str(r["trade_date"]) for r in statistics}
    both_sides = all({r["side"] for r in seats if _compact_date(r["上榜日"]) == day} == {"0", "1"}
                     for day in listing_dates)
    seats_complete = verified_empty or (set(seat_completed) == listing_dates and both_sides and bool(seats))
    classification = classify_lhb(seats, complete=daily_complete and seats_complete)
    result: dict[str, Any] = {
        "observation_status": "verified_empty" if verified_empty else
                              "verified_non_empty" if daily_complete and seats_complete else "partial_non_empty",
        "observation_window_days": 30,
        "lhb_query_coverage": {
            "start": start.isoformat(), "end": q.target.isoformat(),
            "calendar_complete": calendar_complete, "listing_queries_complete": daily_complete,
            "queried_trade_dates": completed, "expected_trade_dates": dates,
            "seat_queries_complete": seats_complete, "hm_detail_complete": hot_complete,
            "overlapping_seat_amounts": (classification.get("lhb_amount_status") or {}).get("reason") == "overlapping_listing_periods",
            "seat_selection": "buy_and_sell",
            "result_count": len(seats),
            "missing_reason": None if daily_complete else "calendar_or_daily_query_incomplete",
        },
    }
    provenance = {}
    if statistics:
        result.update(lhb_statistics=statistics, latest_lhb_date=statistics[0]["trade_date"],
                      lhb_listing_days_30d=len(listing_dates))
        # Multiple listing reasons can have overlapping windows. Preserve each
        # reason instead of incorrectly summing them into one headline amount.
        latest = [r for r in statistics if r["trade_date"] == statistics[0]["trade_date"]]
        totals = {(to_float(r.get("l_buy")), to_float(r.get("l_sell"))) for r in latest}
        if len(totals) == 1:
            buy, sell = next(iter(totals))
            if buy is not None:
                result["buy_top_total"] = buy
            if sell is not None:
                result["sell_top_total"] = sell
    if seats:
        result.update(lhb_records=seats,
                      buy_detail=[r for r in seats if r["side"] == "0"],
                      sell_detail=[r for r in seats if r["side"] == "1"])
        provenance["lhb_records"] = {"origin": "direct", "source_interface": "top_inst",
                                      "source_fields": ["exalter", "buy", "sell", "trade_date"],
                                      "observed_date": seats[0]["上榜日"],
                                      "coverage_scope": "observed_seats_in_30_calendar_days"}
    if daily_complete:
        result.update(lhb_count_30d=len(listing_dates), lhb_count_basis="distinct_listing_dates",
                      lhb_listing_days_30d=len(listing_dates))
        provenance["lhb_count_30d"] = {"origin": "derived", "source_interface": "top_list",
            "method": "count_distinct_trade_dates", "source_fields": ["trade_date"],
            "coverage_scope": "30_calendar_dates_including_as_of_date"}
    result.update(classification)
    # Keep provider labels as evidence only, never use '深股通专用' as a nickname.
    result["hm_detail_evidence"] = hot
    provenance.update({key: {"origin": "derived", "source_interface": "top_inst",
        "method": "native_uzi_seat_keywords" if key == "matched_youzi" else "institutional_and_matched_youzi_only",
        "source_fields": ["exalter", "buy", "sell", "side", "reason"]}
        for key in ("matched_youzi", "inst_vs_youzi", "unclassified_funds") if key in result})
    if verified_empty:
        result.update(lhb_statistics=[], lhb_records=[], lhb_count_30d=0,
                      lhb_listing_days_30d=0, buy_detail=[], sell_detail=[],
                      matched_youzi=[], matched_youzi_detail={})
    if provenance:
        result["_field_provenance"] = provenance
    return result


class TuShareLHBAdapter:
    vendor_name = "tushare"

    def __init__(self, token: str, *, endpoint: str | None = None, timeout: float = 15.0, source_id: str = "tushare") -> None:
        self.token = str(token or "").strip()
        self.endpoint = endpoint
        self.timeout = timeout
        self.source_id = source_id

    def get_lhb_snapshot(self, *, symbol: str, as_of_date: date | None = None) -> dict[str, Any]:
        from .tushare_dimension_router import _Queries
        pro = create_tushare_client(self.token, endpoint=self.endpoint, timeout=self.timeout, source_id=self.source_id)
        queries = _Queries(pro, as_of_date or date.today())
        if hasattr(queries, "deadline"):
            # 20 daily top_list + trade_cal + hm_detail calls need >22s under multi-stock load.
            queries.deadline = max(queries.deadline, time.monotonic() + 55.0)
        data = collect_lhb(queries, tushare_code(symbol))
        if (data.get("observation_status") == "partial_non_empty"
                or data.get("lhb_query_coverage", {}).get("seat_queries_complete") is not True
                or "inst_vs_youzi" not in data):
            # Both direct skills and the native priority wrapper must fall
            # through on a partial window, not merge its seats with a later
            # provider's coverage/count. collect_lhb retains partial evidence
            # for diagnostics and direct interface verification.
            raise ValueError("LHB daily query coverage is incomplete")
        return {"symbol": symbol, **data}
