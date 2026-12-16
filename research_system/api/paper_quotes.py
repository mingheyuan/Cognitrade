"""Explicit quote methods for the simulator and legacy injected quote readers."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Protocol, overload

from research_system.api.finance_market_data_service import FinanceMarketDataService
from research_system.api.paper_accounts import PaperTradingError


class _QuoteReader(Protocol):
    @overload
    def __call__(
        self,
        symbol: str,
        /,
        *,
        refresh: bool,
        asset_type: str,
    ) -> dict[str, object]: ...

    @overload
    def __call__(self, symbol: str, /, *, refresh: bool) -> dict[str, object]: ...


class PaperQuotes:
    market_data: FinanceMarketDataService

    def _resolve_asset_type(
        self,
        *,
        symbol: str,
        asset_type: str | None,
        execution_profile: Mapping[str, object] | None,
    ) -> str:
        if execution_profile and execution_profile.get("asset_type"):
            return str(execution_profile["asset_type"]).strip().lower()
        if asset_type is not None:
            normalized = str(asset_type).strip().lower()
            if normalized not in {"stock", "exchange_fund", "otc_fund"}:
                raise PaperTradingError("invalid_asset_type", "不支持的模拟交易资产类型")
            return normalized
        source = self.market_data
        if type(source) is FinanceMarketDataService:
            return source.infer_asset_type(symbol)
        # An external stock-only reader may not classify instruments.
        inferrer = getattr(source, "infer_asset_type", None)
        if callable(inferrer):
            return str(inferrer(symbol))
        return "stock"

    def _acquire_quote(self, symbol: str, *, refresh: bool, asset_type: str) -> dict[str, object]:
        source = self.market_data
        reader: _QuoteReader
        if type(source) is FinanceMarketDataService:
            reader = source.get_live_quote
        else:
            # Some external readers only have stored quotes, which cannot be used to fill orders.
            candidate = getattr(source, "get_live_quote", None)
            if candidate is None:
                raise PaperTradingError("quote_unavailable", "行情服务不可用", status_code=503)
            reader = candidate
        try:
            return reader(symbol, refresh=refresh, asset_type=asset_type)
        except TypeError:
            # A method bound at runtime can also implement the refresh-only signature.
            return reader(symbol, refresh=refresh)

    def _acquire_realtime_quote(
        self, symbol: str, *, asset_type: str, refresh: bool
    ) -> dict[str, object]:
        source = self.market_data
        reader: _QuoteReader
        if type(source) is FinanceMarketDataService:
            reader = source.get_realtime_quote
        else:
            # External valuation readers can expose only a non-refreshing stored quote.
            candidate = getattr(source, "get_realtime_quote", None)
            if not callable(candidate):
                return self.market_data.get_quote(symbol, refresh=False)
            reader = candidate
        try:
            return reader(symbol, asset_type=asset_type, refresh=refresh)
        except TypeError:
            # Retain the original call order for refresh-only valuation readers.
            return reader(symbol, refresh=refresh)
