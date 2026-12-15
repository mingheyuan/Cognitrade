"""AKShare stock-specific listing dates, seat queries and monthly statistics."""

from __future__ import annotations

import re
from datetime import date, timedelta
from typing import NotRequired, TypedDict

import akshare as ak

from research_system.adapters.akshare.mapping import normalize_row, normalize_value
from research_system.adapters.akshare.queries import TABLE_ERRORS, record_table_failure
from research_system.adapters.vendors.akshare_utils import call_with_retry
from research_system.adapters.vendors.lhb_semantics import classify_lhb

_LHB_STATISTICS_PERIOD = "\u8fd1\u4e00\u6708"
_LHB_SYMBOL_COLUMNS = {
    "\u4ee3\u7801",
    "\u8bc1\u5238\u4ee3\u7801",
    "\u80a1\u7968\u4ee3\u7801",
    "security_code",
    "symbol",
}


class _Coverage(TypedDict):
    start: str
    end: str
    date_query_complete: bool
    listing_queries_complete: bool
    expected_listing_dates: list[str]
    completed_listing_dates: list[str]
    failed_listing_dates: list[dict[str, str]]
    seat_queries_complete: bool
    result_count: int
    seat_selection: str
    completed_side_queries: list[dict[str, str]]
    statistics_error_type: NotRequired[str]


def _parse_symbol(symbol: object) -> str | None:
    raw = str(symbol or "").strip().upper()
    match = re.fullmatch(
        r"(?:([0-9]{6})(?:\.(?:SH|SZ|BJ))?|(?:SH|SZ|BJ)\.?([0-9]{6}))",
        raw,
    )
    return (match.group(1) or match.group(2)) if match else None


def _parse_stat_symbol(value: object) -> str | None:
    normalized = str(normalize_value(value) or "").strip().removesuffix(".0")
    if normalized.isdigit():
        normalized = normalized.zfill(6)
    return _parse_symbol(normalized)


def _parse_listing_date(value: object) -> date:
    normalized = str(value or "").replace("-", "").replace("/", "")
    try:
        parsed = date(int(normalized[:4]), int(normalized[4:6]), int(normalized[6:8]))
    except ValueError:
        raise ValueError("LHB listing dates contain an invalid date") from None
    if parsed == date.min:
        raise ValueError("LHB listing dates contain an invalid date")
    return parsed


def _listing_window(provider_symbol: str, target: date) -> tuple[str | None, _Coverage]:
    window_start = target - timedelta(days=29)
    date_df = call_with_retry(
        lambda: ak.stock_lhb_stock_detail_date_em(symbol=provider_symbol),
        retries=2,
        delay_seconds=0.5,
    )
    if date_df is None or (not date_df.empty and "交易日" not in date_df.columns):
        raise ValueError("LHB listing dates could not be parsed")
    parsed_dates = [_parse_listing_date(value) for value in date_df.get("交易日", [])]
    historical_dates = sorted({value for value in parsed_dates if value <= target})
    dates = sorted(
        (value for value in historical_dates if value >= window_start), reverse=True
    )
    latest_historical_date = (
        historical_dates[-1].strftime("%Y%m%d") if historical_dates else None
    )
    coverage: _Coverage = {
        "start": window_start.isoformat(),
        "end": target.isoformat(),
        "date_query_complete": True,
        "listing_queries_complete": True,
        "expected_listing_dates": [value.strftime("%Y%m%d") for value in dates],
        "completed_listing_dates": [],
        "failed_listing_dates": [],
        "seat_queries_complete": not dates,
        "result_count": 0,
        "seat_selection": "buy_and_sell",
        "completed_side_queries": [],
    }
    return latest_historical_date, coverage


def _empty_window(
    symbol: str, latest_historical_date: str | None, coverage: _Coverage
) -> dict[str, object]:
    # A successful empty date list is a verified zero-event result,
    # not a transport/data-source failure.  Preserve the observation
    # window so report completeness can distinguish it from the
    # native UZI fetcher's unverified empty fallback.
    return {
        "symbol": symbol,
        "latest_lhb_date": None,
        "latest_historical_lhb_date": latest_historical_date,
        "buy_detail": [],
        "sell_detail": [],
        "lhb_statistics": [],
        "lhb_count_30d": 0,
        "lhb_records": [],
        "lhb_listing_days_30d": 0,
        **classify_lhb([], complete=True),
        "lhb_count_basis": "distinct_listing_dates",
        "buy_top_total": None,
        "sell_top_total": None,
        "observation_status": "verified_empty",
        "observation_window_days": 30,
        "lhb_query_coverage": coverage,
    }


def _seat_records(
    provider_symbol: str, day: str, side: str, flag: str
) -> list[dict[str, object]]:
    frame = call_with_retry(
        lambda: ak.stock_lhb_stock_detail_em(
            symbol=provider_symbol, date=day, flag=flag
        ),
        retries=2,
        delay_seconds=0.5,
    )
    if frame is None or frame.empty:
        raise ValueError("Listed date returned no seat records")
    rows = [normalize_row(row) for row in frame.to_dict("records")]
    for row in rows:
        if "营业部名称" not in row:
            for legacy in ("交易营业部名称", "交易营业部"):
                if legacy in row:
                    row["营业部名称"] = row.pop(legacy)
                    break
        if not row.get("营业部名称"):
            raise ValueError("LHB seat name is missing")
        row.update(上榜日=day, side=side, 榜单类型=flag, amount_unit="CNY")
    return rows


def _collect_seats(
    provider_symbol: str, coverage: _Coverage
) -> list[dict[str, object]]:
    records: list[dict[str, object]] = []
    last_error: Exception
    for day in coverage["expected_listing_dates"]:
        complete = True
        for side, flag in (("0", "买入"), ("1", "卖出")):
            try:
                rows = _seat_records(provider_symbol, day, side, flag)
            except TABLE_ERRORS as exc:
                record_table_failure("lhb_detail", exc)
                coverage["failed_listing_dates"].append(
                    {"date": day, "side": side, "error_type": type(exc).__name__}
                )
                complete = False
                last_error = exc
            else:
                records.extend(rows)
                coverage["completed_side_queries"].append({"date": day, "side": side})
        if complete:
            coverage["completed_listing_dates"].append(day)
    coverage["seat_queries_complete"] = not coverage["failed_listing_dates"]
    coverage["result_count"] = len(records)
    if not records:
        # Each queried side either contributed at least one row or raised.
        raise last_error
    return records


def _statistics(symbol: str, coverage: _Coverage) -> list[dict[str, object]]:
    statistics: list[dict[str, object]] = []
    try:
        frame = call_with_retry(
            lambda: ak.stock_lhb_stock_statistic_em(symbol=_LHB_STATISTICS_PERIOD),
            retries=2,
            delay_seconds=0.5,
        )
        target = _parse_stat_symbol(symbol)
        statistics = [
            normalize_row(row)
            for row in frame.to_dict("records")
            if target
            and any(
                str(k).strip().lower() in _LHB_SYMBOL_COLUMNS
                and _parse_stat_symbol(v) == target
                for k, v in row.items()
            )
        ]
    except TABLE_ERRORS as exc:
        record_table_failure("lhb_statistics", exc)
        coverage["statistics_error_type"] = type(exc).__name__
    return statistics[:5]


def _provenance(result: dict[str, object]) -> dict[str, dict[str, object]]:
    source: dict[str, dict[str, object]] = {
        "lhb_records": {
            "origin": "direct",
            "source_interface": "stock_lhb_stock_detail_em",
        },
        "lhb_count_30d": {
            "origin": "derived",
            "source_interface": "stock_lhb_stock_detail_date_em",
            "method": "count_distinct_listing_dates",
            "source_fields": ["交易日"],
        },
    }
    for key, method in (
        ("matched_youzi", "native_uzi_seat_keywords"),
        ("inst_vs_youzi", "institutional_and_matched_youzi_only"),
        ("unclassified_funds", "stock_connect_and_unmatched_seats"),
    ):
        if key in result:
            source[key] = {
                "origin": "derived",
                "source_interface": "stock_lhb_stock_detail_em",
                "method": method,
                "source_fields": ["营业部名称", "买入金额", "卖出金额", "上榜日"],
            }
    return source


class AkShareLHBAdapter:
    vendor_name = "akshare"

    def get_lhb_snapshot(
        self, *, symbol: str, as_of_date: date | None = None
    ) -> dict[str, object]:
        provider_symbol = _parse_symbol(symbol)
        if provider_symbol is None:
            raise ValueError(
                "AkShare LHB requires a six-digit CN stock code, optionally qualified by SH, SZ, or BJ"
            )
        target = as_of_date or date.today()
        latest_historical_date, coverage = _listing_window(provider_symbol, target)
        dates = coverage["expected_listing_dates"]
        if not dates:
            if target >= date.today():
                raise ValueError("Current LHB publication window has not been verified")
            return _empty_window(symbol, latest_historical_date, coverage)
        records = _collect_seats(provider_symbol, coverage)
        statistics = _statistics(symbol, coverage) if as_of_date is None else []
        classification = classify_lhb(
            records, complete=coverage["seat_queries_complete"]
        )
        result: dict[str, object] = {
            "symbol": symbol,
            "latest_lhb_date": records[0]["上榜日"],
            "latest_historical_lhb_date": latest_historical_date,
            "buy_detail": [row for row in records if row["side"] == "0"],
            "sell_detail": [row for row in records if row["side"] == "1"],
            "lhb_records": records,
            "lhb_count_30d": len(dates),
            "lhb_count_basis": "distinct_listing_dates",
            "lhb_listing_days_30d": len(dates),
            "lhb_statistics": statistics,
            "observation_status": "verified_non_empty"
            if coverage["seat_queries_complete"]
            else "partial_non_empty",
            "observation_window_days": 30,
            "lhb_query_coverage": coverage,
            "_field_provenance": _provenance(classification),
        }
        result.update(classification)
        return result
