from __future__ import annotations

from datetime import date, datetime, timedelta
from typing import TYPE_CHECKING

import akshare as ak

from research_system.adapters.akshare.mapping import (
    normalize_ashare_symbol,
    normalize_row,
)
from research_system.adapters.akshare.queries import (
    call_with_retry,
    record_table_failure,
)
from research_system.adapters.vendors import akshare_utils
from research_system.contracts.providers import ProviderError

if TYPE_CHECKING:
    from pandas import DataFrame


def _parse_news_date(value: object) -> date | None:
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    text = str(value or "").strip().replace("/", "-")[:10]
    try:
        parsed = datetime.strptime(text, "%Y-%m-%d" if "-" in text else "%Y%m%d").date()
    except ValueError:
        # Undated articles do not prove publication within the historical window.
        parsed = None
    return parsed


def _filter_news(frame: DataFrame, as_of_date: date) -> DataFrame:
    start = as_of_date - timedelta(days=30)
    for column in ("发布时间", "发布日期", "日期", "date", "publish_time"):
        if column not in frame.columns:
            continue
        parsed = frame[column].map(_parse_news_date)
        return frame[parsed.map(lambda value: value is not None and start <= value <= as_of_date)]
    return frame.iloc[0:0]


def _table_rows(frame: DataFrame | None, limit: int | None) -> list[dict[str, object]]:
    if frame is None or frame.empty:
        return []
    table = frame if limit is None else frame.head(limit)
    return [normalize_row(row) for row in table.to_dict("records")]


class AkShareSentimentAdapter:
    vendor_name = "akshare"

    def get_sentiment_snapshot(self, *, symbol: str, as_of_date: date | None = None) -> dict[str, object]:
        market_symbol = normalize_ashare_symbol(symbol).upper()
        hot_detail_df: DataFrame | None
        hot_latest_df: DataFrame | None
        hot_keywords_df: DataFrame | None
        news_df: DataFrame | None
        if as_of_date is None:
            hot_detail_df = akshare_utils.call_with_retry(
                lambda: ak.stock_hot_rank_detail_em(symbol=market_symbol),
                retries=2,
                delay_seconds=0.5,
            )
            hot_latest_df = akshare_utils.call_with_retry(
                lambda: ak.stock_hot_rank_latest_em(symbol=market_symbol),
                retries=2,
                delay_seconds=0.5,
            )
            hot_keywords_df = akshare_utils.call_with_retry(
                lambda: ak.stock_hot_keyword_em(symbol=market_symbol),
                retries=2,
                delay_seconds=0.5,
            )
        else:
            hot_detail_df = hot_latest_df = hot_keywords_df = None
        try:
            news_df = call_with_retry(lambda: ak.stock_news_em(symbol=symbol), retries=2, delay_seconds=0.5)
        except (ProviderError, OSError) as exc:
            record_table_failure("stock_news", exc)
            news_df = None
        if as_of_date is not None and news_df is not None:
            news_df = _filter_news(news_df, as_of_date)

        facts: dict[str, object] = {
            "symbol": symbol,
            "market_symbol": market_symbol,
            # The latest rank and the universe size may be farther than five rows apart.
            "hot_rank_latest": _table_rows(hot_latest_df, None),
            "hot_rank_detail": _table_rows(hot_detail_df, 10),
            "hot_keywords": _table_rows(hot_keywords_df, 10),
            "news_samples": _table_rows(news_df, 5),
            "current_only_fields_omitted": ["hot_rank_latest", "hot_rank_detail", "hot_keywords"]
            if as_of_date is not None
            else [],
        }
        if not any(
            facts[field]
            for field in (
                "hot_rank_latest",
                "hot_rank_detail",
                "hot_keywords",
                "news_samples",
            )
        ):
            raise ValueError(f"no sentiment data returned for symbol {symbol}")
        return facts
