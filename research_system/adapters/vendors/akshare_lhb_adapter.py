from __future__ import annotations

import re
from datetime import date, timedelta
from typing import Any

import akshare as ak

from research_system.adapters.vendors.akshare_utils import (
    call_with_retry,
    normalize_value,
)
from research_system.adapters.vendors.lhb_semantics import classify_lhb

_LHB_STATISTICS_PERIOD = "\u8fd1\u4e00\u6708"
_LHB_SYMBOL_COLUMNS = {
    "\u4ee3\u7801",
    "\u8bc1\u5238\u4ee3\u7801",
    "\u80a1\u7968\u4ee3\u7801",
    "security_code",
    "symbol",
}


class AkShareLHBAdapter:
    vendor_name = "akshare"

    def get_lhb_snapshot(
        self, *, symbol: str, as_of_date: date | None = None
    ) -> dict[str, Any]:
        provider_symbol = self._provider_symbol(symbol)
        target = as_of_date or date.today()
        window_start = target - timedelta(days=29)
        date_df = call_with_retry(
            lambda: ak.stock_lhb_stock_detail_date_em(symbol=provider_symbol),
            retries=2,
            delay_seconds=0.5,
        )
        if date_df is None or (not date_df.empty and "交易日" not in date_df.columns):
            raise ValueError("LHB listing dates could not be parsed")
        parsed_dates = [self._date_value(value) for value in date_df.get("交易日", [])]
        if date.min in parsed_dates:
            raise ValueError("LHB listing dates contain an invalid date")
        historical_dates = sorted({value for value in parsed_dates if value <= target})
        dates = sorted((value for value in historical_dates if value >= window_start), reverse=True)
        latest_historical_date = (
            historical_dates[-1].strftime("%Y%m%d") if historical_dates else None
        )
        coverage = {
            "start": window_start.isoformat(), "end": target.isoformat(),
            "date_query_complete": True, "listing_queries_complete": True,
            "expected_listing_dates": [value.strftime("%Y%m%d") for value in dates],
            "completed_listing_dates": [], "failed_listing_dates": [],
            "seat_queries_complete": not dates, "result_count": 0,
            "seat_selection": "buy_and_sell", "completed_side_queries": [],
        }
        if not dates:
            if target >= date.today():
                raise ValueError("Current LHB publication window has not been verified")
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

        records: list[dict[str, Any]] = []
        last_error = None
        for listing_date in dates:
            day = listing_date.strftime("%Y%m%d")
            for side, flag in (("0", "买入"), ("1", "卖出")):
                try:
                    frame = call_with_retry(
                        lambda day=day, flag=flag: ak.stock_lhb_stock_detail_em(symbol=provider_symbol, date=day, flag=flag),
                        retries=2, delay_seconds=0.5,
                    )
                    if frame is None or frame.empty:
                        raise ValueError("Listed date returned no seat records")
                    rows = [self._normalize_row(row) for row in frame.to_dict("records")]
                    for row in rows:
                        if "营业部名称" not in row:
                            for legacy in ("交易营业部名称", "交易营业部"):
                                if legacy in row:
                                    row["营业部名称"] = row.pop(legacy)
                                    break
                        if not row.get("营业部名称"):
                            raise ValueError("LHB seat name is missing")
                        row.update(上榜日=day, side=side, 榜单类型=flag, amount_unit="CNY")
                    records.extend(rows)
                    coverage["completed_side_queries"].append({"date": day, "side": side})
                except Exception as exc:
                    coverage["failed_listing_dates"].append({"date": day, "side": side, "error_type": type(exc).__name__})
                    last_error = exc
            if not any(row["date"] == day for row in coverage["failed_listing_dates"]):
                coverage["completed_listing_dates"].append(day)
        coverage["seat_queries_complete"] = not coverage["failed_listing_dates"]
        coverage["result_count"] = len(records)
        if not records:
            raise last_error or ValueError("LHB seat queries did not produce a verified observation")
        latest_date = records[0]["上榜日"]
        statistics: list[dict[str, Any]] = []
        if as_of_date is None:
            try:
                stats_df = call_with_retry(
                    lambda: ak.stock_lhb_stock_statistic_em(symbol=_LHB_STATISTICS_PERIOD),
                    retries=2, delay_seconds=0.5,
                )
                statistics = [self._normalize_row(row) for row in stats_df.to_dict("records")
                              if self._matches_symbol(row, symbol)]
            except Exception as exc:
                coverage["statistics_error_type"] = type(exc).__name__

        result = {
            "symbol": symbol,
            "latest_lhb_date": latest_date,
            "latest_historical_lhb_date": latest_historical_date,
            "buy_detail": [row for row in records if row["side"] == "0"],
            "sell_detail": [row for row in records if row["side"] == "1"],
            "lhb_records": records,
            "lhb_count_30d": len(dates),
            "lhb_count_basis": "distinct_listing_dates",
            "lhb_listing_days_30d": len(dates),
            "lhb_statistics": statistics[:5],
            "observation_status": "verified_non_empty" if coverage["seat_queries_complete"] else "partial_non_empty",
            "observation_window_days": 30,
            "lhb_query_coverage": coverage,
            "_field_provenance": {
                "lhb_records": {"origin": "direct", "source_interface": "stock_lhb_stock_detail_em"},
            },
        }
        result.update(classify_lhb(records, complete=coverage["seat_queries_complete"]))
        result["_field_provenance"].update({
                key: {"origin": "derived", "source_interface": "stock_lhb_stock_detail_em",
                      "method": method, "source_fields": ["营业部名称", "买入金额", "卖出金额", "上榜日"]}
                for key, method in (("lhb_count_30d", "count_distinct_listing_dates"),
                                    ("matched_youzi", "native_uzi_seat_keywords"),
                                    ("inst_vs_youzi", "institutional_and_matched_youzi_only"),
                                    ("unclassified_funds", "stock_connect_and_unmatched_seats"))
                if key in result
        })
        result["_field_provenance"]["lhb_count_30d"]["source_interface"] = "stock_lhb_stock_detail_date_em"
        result["_field_provenance"]["lhb_count_30d"]["source_fields"] = ["交易日"]
        return result

    @staticmethod
    def _split_inst_vs_youzi(records: list[dict[str, Any]]) -> dict[str, float]:
        return classify_lhb(records, complete=True).get("inst_vs_youzi", {})

    @staticmethod
    def _provider_symbol(symbol: str) -> str:
        """Convert CN symbol notation to the six-digit code expected by LHB APIs."""
        raw = str(symbol or "").strip().upper()
        match = re.fullmatch(
            r"(?:([0-9]{6})(?:\.(?:SH|SZ|BJ))?|(?:SH|SZ|BJ)\.?([0-9]{6}))",
            raw,
        )
        if match is None:
            raise ValueError(
                "AkShare LHB requires a six-digit CN stock code, optionally "
                "qualified by SH, SZ, or BJ"
            )
        return match.group(1) or match.group(2)

    @staticmethod
    def _date_value(value: str) -> date:
        normalized = str(value or "").replace("-", "").replace("/", "")
        try:
            return date(
                int(normalized[:4]),
                int(normalized[4:6]),
                int(normalized[6:8]),
            )
        except (TypeError, ValueError):
            return date.min

    @staticmethod
    def _event_count(rows: list[dict[str, Any]], *, default: int) -> int:
        values: list[int] = []
        for row in rows:
            for key in ("上榜次数", "count", "lhb_count_30d"):
                try:
                    value = int(float(row.get(key)))
                except (TypeError, ValueError):
                    continue
                if value >= 0:
                    values.append(value)
        return max(values) if values else default

    def _extract_latest_date(self, df) -> str:
        rows = df.to_dict("records")
        values: list[str] = []
        for row in rows:
            for value in row.values():
                normalized = str(normalize_value(value) or "").strip()
                digits = normalized.replace("-", "").replace("/", "")
                if len(digits) == 8 and digits.isdigit():
                    values.append(digits)
        if not values:
            latest = date.today() - timedelta(days=1)
            return latest.strftime("%Y%m%d")
        return max(values)

    def _normalize_row(self, row: dict[str, Any]) -> dict[str, Any]:
        return {str(key): normalize_value(value) for key, value in row.items()}

    def _matches_symbol(self, row: dict[str, Any], symbol: str) -> bool:
        target = self._symbol_text(symbol)
        if not target:
            return False
        for key, value in row.items():
            if (
                str(key).strip().lower() in _LHB_SYMBOL_COLUMNS
                and self._symbol_text(value) == target
            ):
                return True
        return False

    def _symbol_text(self, value: Any) -> str:
        normalized = str(normalize_value(value) or "").strip()
        normalized = normalized.removesuffix(".0")
        if normalized.isdigit():
            normalized = normalized.zfill(6)
        try:
            return self._provider_symbol(normalized)
        except ValueError:
            return ""

    def _sum_numeric_column(self, df) -> float | None:
        if df is None or getattr(df, "empty", True):
            return None
        for column in df.columns:
            normalized = str(column)
            if (
                "买入" in normalized
                or "卖出" in normalized
                or "金额" in normalized
                or "净额" in normalized
            ):
                try:
                    values = [
                        float(normalize_value(item))
                        for item in df[column].tolist()
                        if item not in (None, "")
                    ]
                    if values:
                        return round(sum(values), 2)
                except Exception:
                    continue
        return None
