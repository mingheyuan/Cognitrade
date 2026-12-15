"""Request parsing and client-visible errors shared by market data operations."""

from __future__ import annotations

from datetime import UTC, date, datetime
from typing import Any

from research_system.common.symbols import normalize_code
from research_system.common.timeutil import parse_date
from research_system.contracts.instruments import AssetType
from research_system.market_data.collection_jobs import market_scope


class MarketDataServiceError(RuntimeError):
    def __init__(
        self,
        code: str,
        message: str,
        *,
        status_code: int = 400,
        details: dict[str, Any] | None = None,
    ) -> None:
        super().__init__(message)
        self.code = str(code)
        self.message = str(message)
        self.status_code = int(status_code)
        self.details = {} if details is None else dict(details)


def parse_market_symbol(value: object) -> str:
    symbol = normalize_code(value)
    if not symbol:
        raise MarketDataServiceError("market_data_symbol_missing", "缺少证券代码")
    return symbol


def parse_market_scope(symbol: str, market: str) -> tuple[str, str]:
    inferred_market, inferred_timezone = market_scope(symbol)
    normalized = str(market or "").strip().upper()
    aliases = {
        "CN": "CN_EQUITY",
        "A": "CN_EQUITY",
        "A_SHARE": "CN_EQUITY",
        "FUND": "CN_FUND",
        "CN_FUND": "CN_FUND",
        "HK": "HK_EQUITY",
        "US": "US_EQUITY",
    }
    resolved_market = aliases.get(normalized, normalized or inferred_market)
    timezone_by_market = {
        "CN_EQUITY": "Asia/Shanghai",
        "HK_EQUITY": "Asia/Hong_Kong",
        "US_EQUITY": "America/New_York",
        "CN_FUND": "Asia/Shanghai",
    }
    return resolved_market, timezone_by_market.get(resolved_market, inferred_timezone)


def parse_asset_type(value: str) -> AssetType | None:
    normalized = str(value or "auto").strip().lower()
    if normalized == "auto":
        return None
    if normalized == "equity":
        return AssetType.STOCK
    if normalized == "fund":
        # A family can contain both exchange and OTC funds; fund_type supplies
        # the namespace hint while the resolver determines the exact subtype.
        return None
    raise MarketDataServiceError(
        "asset_family_invalid",
        "asset_family 必须是 auto、equity 或 fund",
        status_code=422,
    )


def parse_market_date(value: object) -> date:
    try:
        return parse_date(value)
    except ValueError as exc:
        raise MarketDataServiceError(
            "market_data_date_invalid", "日期格式必须为 YYYY-MM-DD"
        ) from exc


def parse_market_timestamp(value: object, field_name: str) -> datetime:
    if isinstance(value, datetime):
        parsed = value
    else:
        try:
            # Keep the accepted legacy separators in addition to the UTC suffix.
            normalized = str(value or "").replace("Z", "+00:00")
            parsed = datetime.fromisoformat(normalized)
        except ValueError as exc:
            raise MarketDataServiceError(
                "market_data_datetime_invalid", f"{field_name} 必须为带时区的 ISO 时间"
            ) from exc
    if parsed.tzinfo is None or parsed.utcoffset() is None:
        raise MarketDataServiceError(
            "market_data_datetime_naive", f"{field_name} 必须包含时区"
        )
    return parsed.astimezone(UTC)
