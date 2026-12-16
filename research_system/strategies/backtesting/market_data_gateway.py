from __future__ import annotations

import math
from collections.abc import Callable, Iterable, Iterator, Mapping
from dataclasses import dataclass
from datetime import date
from importlib import import_module
from typing import Literal, Protocol, TypeAlias, cast

from research_system.common.numbers import first_float
from research_system.common.timeutil import parse_optional_date
from research_system.runtime.event_store import record_runtime_failure
from research_system.strategies.backtesting.instruments import (
    AssetType,
    TradableInstrument,
)
from research_system.strategies.backtesting.result_store import json_content_hash
from research_system.strategies.database import StrategyDatabase
from research_system.strategies.errors import StrategyDomainError


class _PublishedMarketData(Protocol):
    def get_market_data(
        self, query: str, /, *, refresh: bool, as_of_date: date
    ) -> Mapping[str, object]: ...


# Frozen prices may be missing. Legacy fund rows also carry two optional dealing flags.
MarketBar: TypeAlias = dict[str, str | float | bool | None]
SeriesLoader = Callable[[TradableInstrument, date, date, date], Iterable[object]]


def _parse_provider_rows(rows: Iterable[object]) -> Iterator[dict[str, object]]:
    for row in rows:
        if isinstance(row, dict):
            yield row


def _parse_section(value: object) -> Mapping[str, object]:
    return value if isinstance(value, dict) else {}


def _parse_kline_source(payload: Mapping[str, object]) -> dict[str, object]:
    sources = cast(Mapping[str, Mapping[str, object]], payload.get("sources", {}))
    return dict(sources.get("kline") or {})


@dataclass(frozen=True)
class MarketSeries:
    instrument: TradableInstrument
    bars: tuple[MarketBar, ...]
    content_hash: str
    source: dict[str, object]
    degraded_reasons: tuple[str, ...] = ()

    def payload(self) -> dict[str, object]:
        return {
            "instrument": self.instrument.payload(),
            "bars": list(self.bars),
            "content_hash": self.content_hash,
            "source": self.source,
            "degraded_reasons": list(self.degraded_reasons),
        }


class FrozenSeriesLoader(Protocol):
    def __call__(
        self,
        instrument: TradableInstrument,
        /,
        *,
        start_date: date,
        end_date: date,
        as_of_date: date,
    ) -> MarketSeries: ...


def frozen_series_loader(gateway: object) -> FrozenSeriesLoader | None:
    if type(gateway) is MarketDataGateway:
        return gateway.get_frozen_series
    # Injected gateways may support only manifests or ordinary market history.
    loader = getattr(gateway, "get_frozen_series", None)
    return cast(FrozenSeriesLoader, loader) if callable(loader) else None


class MarketDataGateway:
    def __init__(
        self,
        market_data: _PublishedMarketData | None = None,
        *,
        series_loader: SeriesLoader | None = None,
        database: StrategyDatabase | None = None,
    ) -> None:
        self.market_data = market_data
        self.series_loader = series_loader
        self.database = database

    def get_frozen_series(
        self,
        instrument: TradableInstrument,
        *,
        start_date: date,
        end_date: date,
        as_of_date: date,
    ) -> MarketSeries:
        """V2 uses only already-collected data, never the legacy live fallback."""
        from research_system.strategies.backtesting.frozen_market_series import (
            read_frozen_market_rows,
        )

        if end_date > as_of_date:
            raise StrategyDomainError("market_data_as_of_violation", "行情结束日期不能晚于 as_of_date")
        rows: Iterable[Mapping[str, object]]
        source: dict[str, object]
        if self.series_loader is not None:
            rows = list(
                _parse_provider_rows(self.series_loader(instrument, start_date, end_date, as_of_date))
            )
            source = {
                "provider": "injected_series_loader",
                "evidence_mode": "fixture",
                "adjustment": "raw",
                "currency": "CNY",
                "price_unit": "per_share",
            }
        else:
            rows, source = read_frozen_market_rows(
                self.database,
                instrument,
                start_date=start_date,
                end_date=end_date,
                as_of_date=as_of_date,
            )
        # Missing open must remain missing: a synthetic close-as-open would
        # manufacture an execution price that the outcome data never contained.
        normalised = self._normalise_frozen(rows, start_date=start_date, end_date=end_date)
        if not normalised:
            raise StrategyDomainError(
                "market_history_missing_in_data_center", "冻结行情区间没有有效收盘价", status_code=409
            )
        digest = json_content_hash(
            {
                "instrument": instrument.payload(),
                "bars": normalised,
                "source": source,
                "as_of_date": as_of_date,
            }
        )
        missing_open = tuple(
            f"real_open_missing:{bar['date']}" for bar in normalised if bar["open"] is None
        )
        return MarketSeries(instrument, tuple(normalised), digest, source, missing_open)

    @staticmethod
    def _normalise_frozen(
        rows: Iterable[Mapping[str, object]], *, start_date: date, end_date: date
    ) -> list[MarketBar]:
        """The legacy normalizer fills prices; replay must preserve real facts."""
        by_date: dict[str, MarketBar] = {}
        for row in rows:
            day = parse_optional_date(
                row.get("date") or row.get("datetime") or row.get("as_of") or row.get("日期")
            )
            if day is None or not start_date <= day <= end_date:
                continue
            close = _finite_positive(row.get("close"), row.get("收盘"))
            if close is None:
                raise StrategyDomainError(
                    "market_close_unverified",
                    "冻结行情缺少有效真实收盘价",
                    status_code=409,
                    details={"date": day.isoformat()},
                )
            bar: MarketBar = {
                "date": day.isoformat(),
                "open": _finite_positive(row.get("open"), row.get("开盘")),
                "high": _finite_positive(row.get("high"), row.get("最高")),
                "low": _finite_positive(row.get("low"), row.get("最低")),
                "close": close,
                "volume": first_float(row.get("volume"), row.get("成交量")),
                "amount": first_float(row.get("amount"), row.get("成交额")),
            }
            if day.isoformat() in by_date and by_date[day.isoformat()] != bar:
                raise StrategyDomainError(
                    "market_duplicate_date_conflict",
                    "冻结行情同一交易日存在冲突价格",
                    status_code=409,
                    details={"date": day.isoformat()},
                )
            by_date[day.isoformat()] = bar
        return [by_date[key] for key in sorted(by_date)]

    def get_series(
        self,
        instrument: TradableInstrument,
        *,
        start_date: date,
        end_date: date,
        as_of_date: date,
        fund_sources: Iterable[object] = (),
    ) -> MarketSeries:
        if end_date > as_of_date:
            raise StrategyDomainError(
                "market_data_as_of_violation",
                "行情结束日期不能晚于 as_of_date",
            )
        rows: Iterable[Mapping[str, object]]
        source: dict[str, object]
        if self.series_loader is not None:
            rows = list(
                _parse_provider_rows(self.series_loader(instrument, start_date, end_date, as_of_date))
            )
            source = {"provider": "injected_series_loader"}
        elif instrument.asset_type == AssetType.OTC_FUND:
            rows = self._otc_nav_rows(fund_sources, as_of_date=as_of_date)
            source = {"provider": "point_in_time_fund_artifacts"}
        elif instrument.asset_type == AssetType.EXCHANGE_FUND:
            rows, source = self._exchange_fund_rows(
                instrument,
                start_date=start_date,
                end_date=end_date,
                as_of_date=as_of_date,
            )
        elif instrument.asset_type == AssetType.INDEX:
            rows, source = self._index_rows(
                instrument,
                start_date=start_date,
                end_date=end_date,
            )
        else:
            if self.market_data is None:
                raise StrategyDomainError(
                    "market_data_gateway_unavailable", "行情服务不可用", status_code=503
                )
            payload = self.market_data.get_market_data(
                instrument.code,
                refresh=False,
                as_of_date=as_of_date,
            )
            rows = self._kline_rows(payload)
            source = _parse_kline_source(payload)
        bars = self._normalise(
            rows, start_date=start_date, end_date=end_date, asset_type=instrument.asset_type
        )
        if not bars:
            code = (
                "fund_nav_history_unavailable"
                if instrument.asset_type == AssetType.OTC_FUND
                else "market_history_unavailable"
            )
            raise StrategyDomainError(
                code, f"{instrument.name} 在请求区间没有可审计行情", status_code=409
            )
        digest = json_content_hash(
            {"instrument": instrument.payload(), "bars": bars, "as_of_date": as_of_date}
        )
        degraded: list[str] = []
        if instrument.asset_type == AssetType.OTC_FUND and any(
            row.get("purchase_open") is None or row.get("redemption_open") is None for row in bars
        ):
            degraded.append("otc_open_status_unavailable")
        return MarketSeries(
            instrument=instrument,
            bars=tuple(bars),
            content_hash=digest,
            source=source,
            degraded_reasons=tuple(degraded),
        )

    @staticmethod
    def _normalise(
        rows: Iterable[Mapping[str, object]],
        *,
        start_date: date,
        end_date: date,
        asset_type: AssetType,
    ) -> list[MarketBar]:
        by_date: dict[str, MarketBar] = {}
        for raw in rows:
            day = parse_optional_date(
                raw.get("date")
                or raw.get("datetime")
                or raw.get("as_of")
                or raw.get("日期")
                or raw.get("净值日期")
            )
            if day is None or day < start_date or day > end_date:
                continue
            nav = first_float(
                raw.get("unit_nav"),
                raw.get("nav"),
                raw.get("单位净值"),
                raw.get("close"),
                raw.get("收盘"),
            )
            close = (
                nav
                if asset_type == AssetType.OTC_FUND
                else first_float(raw.get("close"), raw.get("收盘"), nav)
            )
            if close is None or close <= 0:
                continue
            if asset_type == AssetType.OTC_FUND:
                open_price = high = low = close
            else:
                # The last candidate is the already parsed close, a non-boolean float.
                open_price = cast(float, first_float(raw.get("open"), raw.get("开盘"), close))
                high = cast(float, first_float(raw.get("high"), raw.get("最高"), close))
                low = cast(float, first_float(raw.get("low"), raw.get("最低"), close))
                if low > high:
                    continue
            by_date[day.isoformat()] = {
                "date": day.isoformat(),
                "open": float(open_price),
                "high": float(high),
                "low": float(low),
                "close": float(close),
                "volume": float(first_float(raw.get("volume"), raw.get("成交量")) or 0.0),
                "amount": float(first_float(raw.get("amount"), raw.get("成交额")) or 0.0),
                "purchase_open": _open_status(
                    raw.get("purchase_open"),
                    raw.get("purchase_status"),
                    raw.get("申购状态"),
                ),
                "redemption_open": _open_status(
                    raw.get("redemption_open"),
                    raw.get("redemption_status"),
                    raw.get("赎回状态"),
                ),
            }
        return [by_date[key] for key in sorted(by_date)]

    @staticmethod
    def _otc_nav_rows(
        fund_sources: Iterable[object],
        *,
        as_of_date: date,
    ) -> list[dict[str, object]]:
        rows: list[dict[str, object]] = []
        for entry in _parse_provider_rows(fund_sources):
            report_as_of = parse_optional_date(entry.get("report_as_of"))
            if report_as_of is None or report_as_of > as_of_date:
                continue
            nested = entry.get("source")
            source = nested if isinstance(nested, dict) else entry
            purchase_status = source.get("purchase_status") or source.get("申购状态")
            redemption_status = source.get("redemption_status") or source.get("赎回状态")
            history = cast(Iterable[object] | None, source.get("nav_history"))
            for raw in _parse_provider_rows(history or ()):
                nav_date = parse_optional_date(
                    raw.get("date") or raw.get("as_of") or raw.get("净值日期")
                )
                if nav_date is None or nav_date > report_as_of:
                    continue
                rows.append(
                    {
                        **raw,
                        "purchase_status": raw.get("purchase_status", purchase_status),
                        "redemption_status": raw.get("redemption_status", redemption_status),
                    }
                )
        return rows

    def _exchange_fund_rows(
        self,
        instrument: TradableInstrument,
        *,
        start_date: date,
        end_date: date,
        as_of_date: date,
    ) -> tuple[list[dict[str, object]], dict[str, object]]:
        if self.market_data is not None:
            try:
                payload = self.market_data.get_market_data(
                    instrument.code,
                    refresh=False,
                    as_of_date=as_of_date,
                )
                rows = self._kline_rows(payload)
                if rows:
                    return rows, _parse_kline_source(payload)
            except (ValueError, OSError, StrategyDomainError) as exc:
                # Only an unavailable published history should trigger the configured sources.
                record_runtime_failure("backtest.fund_bundle", exc)
        try:
            ak = import_module("akshare")
        except ImportError as exc:
            raise StrategyDomainError(
                "fund_market_history_unavailable",
                "ETF/LOF 行情适配器不可用",
                status_code=503,
            ) from exc
        # AKShare releases expose different subsets of these optional fund APIs.
        endpoints = (
            ("fund_etf_hist_em", getattr(ak, "fund_etf_hist_em", None)),
            ("fund_lof_hist_em", getattr(ak, "fund_lof_hist_em", None)),
        )
        params = {
            "symbol": instrument.code,
            "period": "daily",
            "start_date": start_date.strftime("%Y%m%d"),
            "end_date": end_date.strftime("%Y%m%d"),
            "adjust": "",
        }
        return _request_history(
            ((name, operation, params) for name, operation in endpoints),
            provider="eastmoney_via_akshare",
            failure_event="backtest.fund_history",
            error_code="fund_market_history_unavailable",
            error_message=f"{instrument.name} 没有可用的 ETF/LOF 历史行情",
        )

    @staticmethod
    def _kline_rows(payload: Mapping[str, object]) -> list[dict[str, object]]:
        """Read both legacy ``bars`` and Bundle-native ``ohlcv`` projections."""

        sections = _parse_section(payload.get("sections"))
        kline = _parse_section(sections.get("kline"))
        history = _parse_section(kline.get("history"))
        rows = kline.get("bars") or kline.get("ohlcv") or history.get("bars") or history.get("ohlcv")
        return [dict(row) for row in _parse_provider_rows(cast(Iterable[object], rows or ()))]

    @staticmethod
    def _index_rows(
        instrument: TradableInstrument,
        *,
        start_date: date,
        end_date: date,
    ) -> tuple[list[dict[str, object]], dict[str, object]]:
        try:
            ak = import_module("akshare")
        except ImportError as exc:
            raise StrategyDomainError(
                "benchmark_history_unavailable",
                "指数基准行情适配器不可用",
                status_code=503,
            ) from exc
        # Each optional index API has its own accepted parameters.
        operations = (
            (
                "stock_zh_index_hist_csindex",
                getattr(ak, "stock_zh_index_hist_csindex", None),
                {
                    "symbol": instrument.code,
                    "start_date": start_date.strftime("%Y%m%d"),
                    "end_date": end_date.strftime("%Y%m%d"),
                },
            ),
            (
                "index_zh_a_hist",
                getattr(ak, "index_zh_a_hist", None),
                {
                    "symbol": instrument.code,
                    "period": "daily",
                    "start_date": start_date.strftime("%Y%m%d"),
                    "end_date": end_date.strftime("%Y%m%d"),
                },
            ),
        )
        return _request_history(
            operations,
            provider="akshare",
            failure_event="backtest.index_history",
            error_code="benchmark_history_unavailable",
            error_message=f"基准 {instrument.name} 没有可用历史行情",
        )


def _request_history(
    operations: Iterable[tuple[str, object, dict[str, str]]],
    *,
    provider: str,
    failure_event: Literal["backtest.index_history", "backtest.fund_history"],
    error_code: str,
    error_message: str,
) -> tuple[list[dict[str, object]], dict[str, object]]:
    diagnostics: list[str] = []
    for endpoint, operation, kwargs in operations:
        if not callable(operation):
            continue
        try:
            frame = operation(**kwargs)
            rows = frame.to_dict("records") if frame is not None else []
            if rows:
                break
        except Exception as exc:  # noqa: BLE001 - AKShare endpoints can fail independently during I/O or frame conversion.
            record_runtime_failure(failure_event, exc)
            diagnostics.append(f"{endpoint}:{exc.__class__.__name__}")
    else:
        raise StrategyDomainError(
            error_code, error_message, status_code=409, details={"provider_attempts": diagnostics}
        )
    return list(_parse_provider_rows(rows)), {
        "provider": provider,
        "endpoint": endpoint,
        "adjustment": "raw",
    }


def _finite_positive(*values: object) -> float | None:
    value = first_float(*values)
    return value if value is not None and math.isfinite(value) and value > 0 else None


def _open_status(*values: object) -> bool | None:
    for value in values:
        if value is None or value == "":
            continue
        if isinstance(value, bool):
            return value
        normalized = str(value).strip().lower()
        if normalized in {"1", "true", "open", "开放", "开放申购", "开放赎回", "正常"}:
            return True
        if normalized in {"0", "false", "closed", "暂停", "暂停申购", "暂停赎回", "封闭"}:
            return False
    return None


__all__ = ["MarketDataGateway", "MarketSeries"]
