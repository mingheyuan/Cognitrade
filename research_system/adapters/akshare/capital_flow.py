"""Individual capital flows and the optional current market ranking."""

from __future__ import annotations

from datetime import date, datetime
from typing import TYPE_CHECKING, Protocol, cast

import akshare
from requests.exceptions import RequestException

from research_system.adapters.akshare.client import call_with_retry
from research_system.adapters.akshare.mapping import (
    normalize_ashare_symbol,
    normalize_row,
)
from research_system.adapters.vendors.provider_execution import (
    classify_provider_exception,
)
from research_system.common.timeutil import parse_date_object

if TYPE_CHECKING:
    from pandas import DataFrame


class FlowSource(Protocol):
    def stock_individual_fund_flow(self, *, stock: str, market: str) -> DataFrame: ...
    def stock_main_fund_flow(self, *, symbol: str) -> DataFrame | None: ...


ak = cast(FlowSource, akshare)
_DATE_COLUMNS = ("日期", "交易日期", "trade_date", "date")


def _parse_flow_date(row_or_value: object) -> date:
    value = row_or_value
    if isinstance(row_or_value, dict):
        value = next(
            (
                row_or_value[k]
                for k in _DATE_COLUMNS
                if row_or_value.get(k) not in (None, "")
            ),
            None,
        )
    day = parse_date_object(value)
    if day is not None:
        return day
    text = str(value or "").strip().replace("/", "-")[:10]
    try:
        parsed = datetime.strptime(text, "%Y-%m-%d" if "-" in text else "%Y%m%d").date()
    except ValueError:
        # Undated rows sort last in live views and are excluded from historical views.
        parsed = date.min
    return parsed


def _visible_flows(frame: DataFrame, as_of_date: date) -> DataFrame:
    for column in _DATE_COLUMNS:
        if column in frame.columns:
            parsed = frame[column].map(_parse_flow_date)
            return frame[
                parsed.map(lambda value: value != date.min and value <= as_of_date)
            ]
    return frame.iloc[0:0]


def _parse_current_rank(symbol: str, code: str) -> tuple[dict[str, object] | None, str]:
    try:
        frame = call_with_retry(
            lambda: ak.stock_main_fund_flow(symbol="全部股票"),
            retries=2,
            delay_seconds=0.5,
        )
    except (OSError, RequestException) as exc:
        # An optional market rank failure must still leave the stock's own flow visible.
        return None, classify_provider_exception(exc)
    if frame is None:
        return None, "not_queried_for_historical_point_in_time"
    if frame.empty:
        return None, "no_data"
    for row in frame.to_dict("records"):
        raw = row.get("代码") or row.get("股票代码") or row.get("代码 ")
        candidate = str(raw or "").strip().lower()[-6:]
        if candidate in (symbol, code):
            return normalize_row(row), "available"
    return None, "no_match"


class AkShareCapitalFlowAdapter:
    vendor_name = "akshare"

    def get_capital_flow_snapshot(
        self, *, symbol: str, as_of_date: date | None = None
    ) -> dict[str, object]:
        normalized = normalize_ashare_symbol(symbol.partition(".")[0])
        code = normalized[-6:]
        market = (
            "sh"
            if normalized.startswith("sh")
            else "bj"
            if normalized.startswith("bj")
            else "sz"
        )
        individual_df = call_with_retry(
            lambda: ak.stock_individual_fund_flow(stock=code, market=market),
            retries=2,
            delay_seconds=0.5,
        )
        if as_of_date is not None:
            individual_df = _visible_flows(individual_df, as_of_date)
        if individual_df.empty:
            raise ValueError(f"no capital flow data returned for symbol {symbol}")
        if as_of_date is None:
            rank_row, main_rank_status = _parse_current_rank(symbol, code)
        else:
            rank_row, main_rank_status = (
                None,
                "not_queried_for_historical_point_in_time",
            )
        rows = [normalize_row(item) for item in individual_df.to_dict("records")]
        rows.sort(key=_parse_flow_date, reverse=True)
        latest = rows[0]
        recent = rows[:20]
        return {
            "symbol": symbol,
            "market": market,
            "latest_flow": latest,
            "recent_flows": recent,
            "main_flow_rank": rank_row,
            "main_flow_rank_status": main_rank_status,
        }
