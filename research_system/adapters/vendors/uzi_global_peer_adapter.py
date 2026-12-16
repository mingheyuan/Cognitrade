"""UZI 3.9.4 global peer discovery and comparable-financial adapter.

This is a Pack-owned adaptation of the pure capability introduced by UZI at
``22e65f2``.  It has no import or runtime dependency on the external UZI
repository.  Network access is restricted to fixed Yahoo hosts and validated
symbols.  Native reported values are retained; cross-currency comparisons use
only explicitly FX-normalized ``*_base`` fields.
"""

from __future__ import annotations

import logging
import math
import os
import re
import statistics
import time
from collections.abc import Iterable, Mapping
from copy import deepcopy
from datetime import datetime, timedelta, timezone
from datetime import time as day_time
from threading import Lock
from typing import Any, cast

import requests

from research_system.adapters.vendors.market_router import MarketRouter
from research_system.adapters.vendors.provider_execution import (
    query_provider,
    safe_provider_error_type,
)
from research_system.common.numbers import to_float
from research_system.common.records import iter_records, parse_section
from research_system.contracts.providers import ProviderError

_LOGGER = logging.getLogger(__name__)
# requests exceptions are OSErrors. Invalid time series can fail at the
# object, field, timestamp or numeric conversion boundary.
_SERIES_ERRORS = (OSError, RuntimeError, ValueError, TypeError, AttributeError, LookupError, OverflowError, ImportError)



UZI_GLOBAL_PEER_SOURCE_COMMIT = "1306528f989987a79547d550f206ad93e48c5772"

_YAHOO_FACTS = {
    "annualTotalRevenue": "revenue",
    "annualGrossProfit": "gross_profit",
    "annualOperatingIncome": "operating_income",
    "annualNetIncome": "net_income",
    "annualStockholdersEquity": "equity",
    "annualOperatingCashFlow": "operating_cash_flow",
    "annualCapitalExpenditure": "capital_expenditure",
}
_LEGAL_SUFFIXES = re.compile(
    r"\b(incorporated|inc|corporation|corp|company|co|limited|ltd|plc|group|holdings?)\b",
    re.IGNORECASE,
)
_COMPARABLE_METRICS = (
    "revenue_base",
    "net_income_base",
    "gross_margin",
    "operating_margin",
    "net_margin",
    "roe",
    "free_cash_flow_base",
)


def calculate_peer_ratio(numerator: Any, denominator: Any) -> float | None:
    num = to_float(numerator)
    den = to_float(denominator)
    if num is None or den in (None, 0):
        return None
    return round(num / den * 100, 2)


def to_yahoo_symbol(symbol: str) -> str:
    raw = str(symbol or "").strip().upper()
    route = MarketRouter().classify(symbol=raw)
    if route.market == "cn_equity":
        suffix = {"sh": "SS", "sz": "SZ", "bj": "BJ"}.get(route.exchange)
        if not suffix:
            raise ValueError(f"unsupported A-share exchange for {symbol!r}")
        return f"{route.normalized_symbol}.{suffix}"
    if route.market == "hk_equity":
        code = str(route.normalized_symbol or raw).removesuffix(".HK")
        return f"{str(int(code)).zfill(4)}.HK"
    if route.market == "us_equity":
        return str(route.normalized_symbol or raw).upper()
    if route.market == "global_equity" and route.normalized_symbol:
        return route.normalized_symbol
    raise ValueError(f"unsupported equity symbol for global peer comparison: {symbol!r}")


def normalize_yahoo_timeseries(symbol: str, payload: dict[str, Any]) -> dict[str, Any]:
    periods: dict[str, dict[str, Any]] = {}
    currency: str | None = None
    result = ((payload or {}).get("timeseries") or {}).get("result") or []
    for series in iter_records(result):
        meta_types = cast(Iterable[str], parse_section(series.get("meta")).get("type") or [])
        yahoo_key = next((key for key in meta_types if key in _YAHOO_FACTS), None)
        if yahoo_key is None:
            yahoo_key = next((key for key in _YAHOO_FACTS if key in series), None)
        if yahoo_key is None:
            continue
        canonical_key = _YAHOO_FACTS[yahoo_key]
        for point in iter_records(cast(Iterable[object], series.get(yahoo_key) or [])):
            if point.get("periodType") not in (None, "12M"):
                continue
            period = str(point.get("asOfDate") or "")[:10]
            value = to_float(parse_section(point.get("reportedValue")).get("raw"))
            if not period or value is None:
                continue
            currency = currency or cast(str | None, point.get("currencyCode"))
            periods.setdefault(period, {})[canonical_key] = value

    for facts in periods.values():
        facts["gross_margin"] = calculate_peer_ratio(facts.get("gross_profit"), facts.get("revenue"))
        facts["operating_margin"] = calculate_peer_ratio(facts.get("operating_income"), facts.get("revenue"))
        facts["net_margin"] = calculate_peer_ratio(facts.get("net_income"), facts.get("revenue"))
        facts["roe"] = calculate_peer_ratio(facts.get("net_income"), facts.get("equity"))
        ocf = to_float(facts.get("operating_cash_flow"))
        capex = to_float(facts.get("capital_expenditure"))
        if ocf is not None and capex is not None:
            facts["free_cash_flow"] = ocf + capex if capex < 0 else ocf - capex
    return {
        "symbol": symbol,
        "basis": "annual",
        "currency": currency,
        "periods": dict(sorted(periods.items())),
        "source": "yahoo_fundamentals_timeseries",
    }


def _fx_provenance(rates: dict[str, float]) -> Mapping[str, dict[str, object]]:
    from ..tushare.fx import FxRates

    if type(rates) is FxRates:
        return rates.metadata
    # External FX sources can supply ordinary yearly rates without provenance.
    return getattr(rates, "metadata", {})


def apply_yearly_fx(
    financials: dict[str, Any],
    yearly_rates: dict[str, float],
    base_currency: str = "USD",
) -> dict[str, Any]:
    result = dict(financials)
    result["base_currency"] = base_currency
    periods: dict[str, dict[str, Any]] = {}
    provenance = _fx_provenance(yearly_rates)
    used_provenance = {}
    for period, raw_facts in (financials.get("periods") or {}).items():
        facts = dict(raw_facts or {})
        rate = to_float(yearly_rates.get(str(period)[:4]))
        if rate is not None and rate > 0:
            facts["fx_rate_to_base"] = rate
            if provenance.get(str(period)[:4]):
                facts["fx_rate_metadata"] = deepcopy(provenance[str(period)[:4]])
                used_provenance[str(period)[:4]] = deepcopy(provenance[str(period)[:4]])
            for metric in (
                "revenue", "gross_profit", "operating_income", "net_income", "equity",
                "operating_cash_flow", "capital_expenditure", "free_cash_flow",
            ):
                value = to_float(facts.get(metric))
                if value is not None:
                    facts[f"{metric}_base"] = round(value * rate, 4)
        periods[str(period)] = facts
    result["periods"] = periods
    if used_provenance:
        result["fx_provenance"] = used_provenance
    return result


def issuer_key(name: str) -> str:
    normalized = _LEGAL_SUFFIXES.sub(" ", str(name or ""))
    return re.sub(r"[^a-z0-9\u4e00-\u9fff]+", "", normalized.lower())


def _candidate_score(target: dict[str, Any], candidate: dict[str, Any]) -> tuple[float, list[str]]:
    score = 0.0
    reasons: list[str] = []
    if target.get("industry") and target.get("industry") == candidate.get("industry"):
        score += 40
        reasons.append("细分行业一致")
    if target.get("sector") and target.get("sector") == candidate.get("sector"):
        score += 15
        reasons.append("行业板块一致")

    target_has_base = target.get("market_cap_base") is not None
    candidate_has_base = candidate.get("market_cap_base") is not None
    target_cap = to_float(target.get("market_cap_base") if target_has_base else target.get("market_cap"))
    candidate_cap = to_float(candidate.get("market_cap_base") if candidate_has_base else candidate.get("market_cap"))
    same_currency = bool(
        target.get("currency") and candidate.get("currency")
        and target.get("currency") == candidate.get("currency")
    )
    if (
        (target_has_base and candidate_has_base) or same_currency
    ) and target_cap and target_cap > 0 and candidate_cap and candidate_cap > 0:
        distance = abs(math.log10(candidate_cap / target_cap))
        score += max(0.0, 20.0 * (1.0 - distance / 3.0))
        if distance <= 1:
            reasons.append("规模可比")
    coverage = to_float(candidate.get("data_coverage"))
    if coverage is not None:
        score += max(0.0, min(1.0, coverage)) * 15
        if coverage >= 0.7:
            reasons.append("财务数据完整")
    provider_score = to_float(candidate.get("provider_score"))
    if provider_score is not None:
        score += max(0.0, min(1.0, provider_score)) * 10
    if candidate.get("is_secondary"):
        score -= 25
    return round(max(score, 0.0), 2), reasons or ["候选来源关联"]


def rank_global_candidates(
    target: dict[str, Any],
    candidates: list[dict[str, Any]],
    limit: int = 8,
) -> list[dict[str, Any]]:
    target_symbol = str(target.get("symbol") or "").upper()
    target_issuer = issuer_key(str(target.get("name") or ""))
    best_by_issuer: dict[str, dict[str, Any]] = {}
    for raw in iter_records(candidates or []):
        symbol = str(raw.get("symbol") or "").upper()
        key = issuer_key(str(raw.get("name") or symbol))
        if not symbol or symbol == target_symbol or (target_issuer and key == target_issuer):
            continue
        score, reasons = _candidate_score(target, raw)
        candidate = {**raw, "symbol": symbol, "relevance_score": score, "selection_reasons": reasons}
        current = best_by_issuer.get(key)
        if current is None or score > float(current["relevance_score"]):
            best_by_issuer[key] = candidate
    return sorted(
        best_by_issuer.values(),
        key=lambda item: (float(item["relevance_score"]), float(item.get("data_coverage") or 0)),
        reverse=True,
    )[:max(0, limit)]


class YahooGlobalPeerProvider:
    _BASE = "https://query2.finance.yahoo.com"
    _SYMBOL = re.compile(r"^[A-Z0-9.\-^=]{1,32}$", re.IGNORECASE)
    _FACT_TYPES = ",".join(_YAHOO_FACTS)

    def __init__(self, session=None, yf_module=None, timeout: float = 12.0, *, settings=None, as_of_date=None, trace=None, deadline=None) -> None:
        self.session = session or requests.Session()
        self.settings, self.as_of_date, self.deadline = settings, as_of_date, deadline
        self.source_trace = trace if trace is not None else []
        if yf_module is None:
            try:
                import yfinance as yf_module  # type: ignore
            except ImportError:
                yf_module = None
        self.yf = yf_module
        self.timeout = max(1.0, min(float(timeout), 15.0))

    @classmethod
    def validate_symbol(cls, symbol: str) -> str:
        normalized = str(symbol or "").strip().upper()
        if not cls._SYMBOL.fullmatch(normalized):
            raise ValueError(f"unsupported Yahoo symbol: {symbol!r}")
        return normalized

    def profile(self, symbol: str) -> dict[str, Any]:
        symbol = self.validate_symbol(symbol)
        if self.yf is None:
            return {"symbol": symbol}

        def parse_profile() -> Mapping[str, Any]:
            return self.yf.Ticker(symbol).info or {}

        try:
            info = query_provider("yahoo.profile", parse_profile)
        except ProviderError as exc:
            _LOGGER.warning("yahoo.profile unavailable reason=%s", exc.reason_code)
            return {"symbol": symbol}
        return {
            "symbol": symbol,
            "name": info.get("longName") or info.get("shortName") or symbol,
            "exchange": info.get("exchange"),
            "industry": info.get("industry"),
            "sector": info.get("sector"),
            "market_cap": info.get("marketCap"),
            "currency": info.get("currency"),
            "financial_currency": info.get("financialCurrency"),
            "source": "yfinance_profile",
        }

    @staticmethod
    def _quote_candidate(quote: dict[str, Any]) -> dict[str, Any]:
        symbol = str(quote.get("symbol") or "").upper()
        covered = sum(
            quote.get(field) not in (None, "")
            for field in ("marketCap", "industry", "sector", "trailingPE", "priceToBook")
        ) / 5
        currency = quote.get("currency")
        financial_currency = quote.get("financialCurrency")
        return {
            "symbol": symbol,
            "name": quote.get("longName") or quote.get("shortName") or symbol,
            "exchange": quote.get("exchange"),
            "currency": currency,
            "financial_currency": financial_currency,
            "industry": quote.get("industry"),
            "sector": quote.get("sector"),
            "market_cap": quote.get("marketCap"),
            "pe": quote.get("trailingPE"),
            "pb": quote.get("priceToBook"),
            "data_coverage": round(covered, 2),
            "is_secondary": bool(currency and financial_currency and currency != financial_currency),
            "source": "yfinance_equity_screener",
        }

    def discover(self, target_symbol: str, limit: int = 30) -> list[dict[str, Any]]:
        target = self.profile(target_symbol)
        industry = target.get("industry")
        if self.yf is None or not industry:
            return []

        def screen() -> Mapping[str, Any] | None:
            query = self.yf.EquityQuery("EQ", ["industry", industry])
            return self.yf.screen(
                query,
                size=max(20, min(100, limit * 5)),
                sortField="intradaymarketcap",
                sortAsc=False,
            )

        try:
            result = query_provider("yahoo.screen", screen)
        except ProviderError as exc:
            _LOGGER.warning("yahoo.screen unavailable reason=%s", exc.reason_code)
            return []
        if not result:
            return []
        quotes = [row for row in result.get("quotes") or [] if isinstance(row, dict) and row.get("symbol")]
        quote_count = max(1, len(quotes))
        candidates = []
        for index, quote in enumerate(quotes):
            candidate = self._quote_candidate(quote)
            candidate["industry"] = candidate.get("industry") or target.get("industry")
            candidate["sector"] = candidate.get("sector") or target.get("sector")
            candidate["provider_score"] = round(1 - index / quote_count, 4)
            candidates.append(candidate)
        return rank_global_candidates(target, candidates, limit=limit)

    def financials(self, symbol: str, years: int = 6) -> dict[str, Any]:
        symbol = self.validate_symbol(symbol)
        from ..tushare.global_financials import (
            collect_preferred_global_financials,
            merge_annual_facts,
        )
        preferred = collect_preferred_global_financials(symbol, years, settings=self.settings,
            as_of_date=self.as_of_date, trace=self.source_trace, deadline=self.deadline)
        if self.as_of_date is not None:
            self.source_trace.append({"source_id": "yahoo", "symbol": symbol, "status": "not_queried",
                                      "reason": "timeseries_has_no_historical_publication_proof"})
            return {**preferred, "source_trace": list(self.source_trace)}
        try:
            other = self._yahoo_financials(symbol, years)
        except _SERIES_ERRORS as exc:
            _LOGGER.warning("yahoo.annual unavailable type=%s", safe_provider_error_type(exc))
            self.source_trace.append({"source_id": "yahoo", "symbol": symbol, "status": "provider_unavailable", "error_type": type(exc).__name__})
            if preferred.get("periods"):
                return preferred
            raise
        result = merge_annual_facts(preferred, other, provider="yahoo")
        self.source_trace.append({"source_id": "yahoo", "symbol": symbol,
                                  "status": "available" if other.get("periods") else "data_gap"})
        result["source_trace"] = list(self.source_trace)
        return result

    def _yahoo_financials(self, symbol: str, years: int = 6) -> dict[str, Any]:
        timeout = self.timeout
        if self.deadline is not None:
            timeout = min(timeout, float(self.deadline) - time.monotonic())
            if timeout <= 0:
                raise TimeoutError("global_financial_source_deadline_exhausted")
        now = int(time.time())
        response = self.session.get(
            f"{self._BASE}/ws/fundamentals-timeseries/v1/finance/timeseries/{symbol}",
            params={
                "symbol": symbol,
                "type": self._FACT_TYPES,
                "period1": now - max(2, min(years, 10)) * 366 * 86400,
                "period2": now,
            },
            headers={"User-Agent": "Cognitrade/UZI-3.9.4 global-peer-comparison"},
            timeout=timeout,
        )
        response.raise_for_status()
        return normalize_yahoo_timeseries(symbol, response.json())


class YahooFxProvider:
    """Host bridge: preferred TuShare annual FX, then bounded Yahoo fallback.

    The public name/signature remains compatible with native UZI. Original
    financial-currency amounts are retained by apply_yearly_fx in every case.
    """
    _BASE = "https://query1.finance.yahoo.com"
    _CURRENCY = re.compile(r"^[A-Z]{3}$")

    def __init__(self, session=None, timeout: float = 12.0, *, settings=None,
                 as_of_date=None, trace=None, deadline=None) -> None:
        self.session = session or requests.Session()
        self.timeout = max(1.0, min(float(timeout), 15.0))
        self.settings, self.as_of_date = settings, as_of_date
        self.source_trace = trace if trace is not None else []
        self.deadline = deadline
        self.last_rates = None

    def _chart(self, symbol: str, years: int) -> dict[str, float]:
        from ..tushare.fx import FxRates, fx_window

        if not re.fullmatch(r"[A-Z]{6}=X", symbol):
            raise ValueError("unsupported FX chart symbol")
        start, end = fx_window(years, self.as_of_date)
        timeout = self.timeout
        if self.deadline is not None:
            timeout = min(timeout, float(self.deadline) - time.monotonic())
            if timeout <= 0:
                raise TimeoutError("FX source budget exceeded")
        response = self.session.get(
            f"{self._BASE}/v8/finance/chart/{symbol}",
            params={
                "period1": int(datetime.combine(start, day_time.min, tzinfo=timezone.utc).timestamp()),
                "period2": int(datetime.combine(end + timedelta(days=1), day_time.min, tzinfo=timezone.utc).timestamp()),
                "interval": "1d", "events": "history",
            },
            headers={"User-Agent": "Cognitrade/UZI-3.9.4 global-peer-comparison"},
            timeout=timeout,
        )
        response.raise_for_status()
        results = (((response.json() or {}).get("chart") or {}).get("result") or [])
        if not results:
            return FxRates()
        series = results[0]
        timestamps = series.get("timestamp") or []
        closes = ((((series.get("indicators") or {}).get("quote") or [{}])[0]).get("close") or [])
        points, conflicts = {}, set()
        for timestamp, close in zip(timestamps, closes):
            value = to_float(close)
            if value is None or value <= 0 or isinstance(timestamp, bool):
                continue
            try:
                day = datetime.fromtimestamp(float(timestamp), tz=timezone.utc).date()
            except (TypeError, ValueError, OverflowError, OSError):
                continue
            if not start <= day <= end:
                continue
            if day in points and points[day] != value:
                conflicts.add(str(day.year))
            points[day] = value
        grouped = {}
        for day, value in points.items():
            if str(day.year) not in conflicts:
                grouped.setdefault(str(day.year), []).append((day, value))
        values, metadata = {}, {}
        for year, rows in grouped.items():
            mean = math.fsum(value for _, value in rows) / len(rows)
            if not math.isfinite(mean) or round(mean, 8) <= 0:
                continue
            values[year] = round(mean, 8)
            metadata[year] = {"provider": "yahoo", "origin": "derived", "source_interface": "yahoo_chart_fx",
                "source_fields": ["timestamp", "close"], "method": "yearly_mean_daily_close",
                "pair": symbol, "direction": "direct", "observation_count": len(rows),
                "observed_start": min(day for day, _ in rows).isoformat(),
                "observed_date": max(day for day, _ in rows).isoformat(),
                "latest_complete_gmt_date": end.isoformat(),
                "coverage_scope": "observed_completed_GMT_daily_quotes_in_calendar_year",
                "price_basis": "Yahoo_close"}
        return FxRates(values, metadata=metadata)

    def rates(self, source_currency: str, base_currency: str = "USD", years: int = 6) -> dict[str, float]:
        from ..tushare.fx import (
            FxRates,
            collect_preferred_fx_rates,
            currencies,
            fx_window,
        )

        source, base = currencies(source_currency, base_currency)
        start, end = fx_window(years, self.as_of_date)
        needed = {str(year) for year in range(start.year, end.year + 1)}
        preferred = collect_preferred_fx_rates(source, base, years, settings=self.settings,
            as_of_date=self.as_of_date, trace=self.source_trace, deadline=self.deadline)
        result = FxRates(preferred, metadata=preferred.metadata)
        for inverse in (False, True):
            if needed <= result.keys():
                break
            symbol = f"{base}{source}=X" if inverse else f"{source}{base}=X"
            try:
                observed = self._chart(symbol, years)
            except _SERIES_ERRORS as exc:
                _LOGGER.warning("yahoo.chart unavailable type=%s", safe_provider_error_type(exc))
                self.source_trace.append({"source_id": "yahoo", "source_interface": "yahoo_chart_fx",
                    "pair": symbol, "status": "provider_unavailable", "error_type": type(exc).__name__})
                continue
            filled = []
            for year in sorted(needed - result.keys()):
                rate = to_float(observed.get(year))
                if rate is None or rate <= 0:
                    continue
                rate = round(1 / rate, 8) if inverse else rate
                if not math.isfinite(rate) or rate <= 0:
                    continue
                result[year] = rate
                meta = dict(_fx_provenance(observed).get(year) or {})
                result.metadata[year] = {**meta, "provider": "yahoo", "origin": "derived", "pair": symbol,
                    "direction": "inverse" if inverse else "direct",
                    "method": "reciprocal_of_yearly_mean_daily_close" if inverse else "yearly_mean_daily_close"}
                filled.append(year)
            self.source_trace.append({"source_id": "yahoo", "source_interface": "yahoo_chart_fx", "pair": symbol,
                "status": "available" if filled else "data_gap", "years": filled})
        result.trace = list(self.source_trace)
        self.last_rates = result
        return result


def _latest_facts(financials: dict[str, Any]) -> tuple[str | None, dict[str, Any]]:
    periods = financials.get("periods") or {}
    if not periods:
        return None, {}
    period = max(periods)
    return period, dict(periods.get(period) or {})


def _benchmarks(peers: list[dict[str, Any]]) -> dict[str, Any]:
    grouped: dict[str, dict[str, list[float]]] = {}
    for peer in peers:
        for period, facts in (peer.get("financials") or {}).get("periods", {}).items():
            year = str(period)[:4]
            if len(year) != 4 or not isinstance(facts, dict):
                continue
            for metric in _COMPARABLE_METRICS:
                value = to_float(facts.get(metric))
                if value is not None:
                    grouped.setdefault(metric, {}).setdefault(year, []).append(value)
    result: dict[str, Any] = {}
    for metric, years in grouped.items():
        result[metric] = {}
        for year, values in sorted(years.items()):
            ordered = sorted(values)
            if len(ordered) >= 2:
                quartiles = statistics.quantiles(ordered, n=4)
                p25, p75 = quartiles[0], quartiles[2]
            else:
                p25 = p75 = ordered[0]
            result[metric][year] = {
                "min": round(ordered[0], 2),
                "p25": round(p25, 2),
                "median": round(statistics.median(ordered), 2),
                "p75": round(p75, 2),
                "max": round(ordered[-1], 2),
                "n": len(ordered),
            }
    return result


def _target_percentile(target_financials: dict[str, Any], peers: list[dict[str, Any]]) -> dict[str, float]:
    if len(peers) < 3:
        return {}
    target_period, target_facts = _latest_facts(target_financials)
    if not target_period:
        return {}
    year = target_period[:4]
    result: dict[str, float] = {}
    for metric in _COMPARABLE_METRICS:
        target_value = to_float(target_facts.get(metric))
        values = []
        for peer in peers:
            periods = (peer.get("financials") or {}).get("periods") or {}
            matching = [facts for period, facts in periods.items() if str(period).startswith(year)]
            if matching:
                value = to_float(matching[-1].get(metric))
                if value is not None:
                    values.append(value)
        if target_value is not None and len(values) >= 3:
            result[metric] = round(sum(value < target_value for value in values) / len(values) * 100, 1)
    return result


def build_global_peer_comparison(
    target_symbol: str,
    provider: YahooGlobalPeerProvider | None = None,
    limit: int = 8,
) -> dict[str, Any]:
    provider = provider or YahooGlobalPeerProvider()
    target_symbol = (
        provider.validate_symbol(target_symbol)
        # Only injected discovery providers can omit a symbol validator.
        if type(provider) is YahooGlobalPeerProvider or hasattr(provider, "validate_symbol")
        else str(target_symbol or "").strip().upper()
    )
    target_profile = provider.profile(target_symbol)
    failures: dict[str, str] = {}
    try:
        target_financials = provider.financials(target_symbol)
    except _SERIES_ERRORS as exc:
        _LOGGER.warning("yahoo.target unavailable type=%s", safe_provider_error_type(exc))
        target_financials = {"symbol": target_symbol, "basis": "annual", "periods": {}}
        failures[target_symbol] = f"{type(exc).__name__}: {str(exc)[:160]}"
    peers = []
    candidate_limit = min(max(1, limit) * 2, 24)
    for candidate in provider.discover(target_symbol, limit=candidate_limit)[:candidate_limit]:
        if len(peers) >= limit:
            break
        symbol = str(candidate.get("symbol") or "")
        if not symbol:
            continue
        try:
            financials = provider.financials(symbol)
            if not financials.get("periods"):
                raise ValueError("empty annual financial series")
        except _SERIES_ERRORS as exc:
            _LOGGER.warning("yahoo.peer unavailable type=%s", safe_provider_error_type(exc))
            failures[symbol] = f"{type(exc).__name__}: {str(exc)[:160]}"
            continue
        peers.append({**candidate, "financials": financials})
    return {
        "target": {**target_profile, "financials": target_financials},
        "peers": peers,
        "peer_count": len(peers),
        "benchmarks": _benchmarks(peers),
        "target_percentile": _target_percentile(target_financials, peers),
        "conclusion_status": "ready" if len(peers) >= 3 else "insufficient_peers",
        "failed_symbols": sorted(failures),
        "failures": failures,
        "source": "global_peer_provider_registry",
        "source_commit": UZI_GLOBAL_PEER_SOURCE_COMMIT,
    }


def apply_comparison_fx(
    result: dict[str, Any],
    fx_provider: YahooFxProvider,
    base_currency: str = "USD",
) -> dict[str, Any]:
    out = dict(result)
    rates_by_currency: dict[str, dict[str, float]] = {}

    def convert(financials: dict[str, Any]) -> dict[str, Any]:
        currency = str(financials.get("currency") or "").upper()
        if not currency:
            return financials
        if currency not in rates_by_currency:
            try:
                rates_by_currency[currency] = fx_provider.rates(currency, base_currency)
            except _SERIES_ERRORS as exc:
                _LOGGER.warning("yahoo.rates unavailable type=%s", safe_provider_error_type(exc))
                rates_by_currency[currency] = {}
        rates = rates_by_currency[currency]
        return apply_yearly_fx(financials, rates, base_currency) if rates else financials

    target = dict(out.get("target") or {})
    target["financials"] = convert(dict(target.get("financials") or {}))
    out["target"] = target
    peers = []
    for raw_peer in out.get("peers") or []:
        peer = dict(raw_peer)
        peer["financials"] = convert(dict(peer.get("financials") or {}))
        peers.append(peer)
    out["peers"] = peers
    out["base_currency"] = base_currency
    out["benchmarks"] = _benchmarks(peers)
    out["target_percentile"] = _target_percentile(target["financials"], peers)
    out["fx_currencies"] = sorted(currency for currency, rates in rates_by_currency.items() if rates)
    out["fx_sources"] = {currency: deepcopy(_fx_provenance(rates))
                         for currency, rates in rates_by_currency.items() if rates}
    return out


_CACHE: dict[tuple[str, int, str], tuple[float, dict[str, Any]]] = {}
_CACHE_LOCK = Lock()
_CACHE_TTL_SECONDS = 90 * 86400


def fetch_global_peer_comparison(
    symbol: str,
    *,
    basic: dict[str, Any] | None = None,
    limit: int = 8,
    provider: YahooGlobalPeerProvider | None = None,
    fx_provider: YahooFxProvider | None = None,
    use_cache: bool = True,
) -> dict[str, Any]:
    yahoo_symbol = to_yahoo_symbol(symbol)
    bounded_limit = max(3, min(int(limit), 12))
    # Existing cached Yahoo-only conversions must not bypass a newly enabled
    # preferred FX source. The policy fingerprint contains no credentials.
    from research_system.adapters.finance import finance

    source_policy_cache_key = finance.source_policy.source_policy_cache_key
    cache_key = (yahoo_symbol, bounded_limit, f"fx-priority-v1:{source_policy_cache_key() or 'yahoo'}")
    if provider is None and fx_provider is None and use_cache:
        with _CACHE_LOCK:
            hit = _CACHE.get(cache_key)
            if hit and time.monotonic() - hit[0] <= _CACHE_TTL_SECONDS:
                return deepcopy(hit[1])

    result = build_global_peer_comparison(yahoo_symbol, provider=provider, limit=bounded_limit)
    result = apply_comparison_fx(result, fx_provider or YahooFxProvider(), "USD")
    target = result.setdefault("target", {})
    if basic:
        target["uzi_symbol"] = symbol
        target["name"] = basic.get("name") or basic.get("公司名称") or target.get("name")
        target["local_industry"] = basic.get("industry") or target.get("local_industry")
    if provider is None and fx_provider is None and use_cache:
        with _CACHE_LOCK:
            _CACHE[cache_key] = (time.monotonic(), deepcopy(result))
    return result


def global_peers_to_comps(comparison: dict[str, Any]) -> list[dict[str, Any]]:
    result = []
    for peer in comparison.get("peers") or []:
        periods = (peer.get("financials") or {}).get("periods") or {}
        if not periods:
            continue
        ordered = sorted(periods)
        latest = periods[ordered[-1]] or {}
        growth = None
        if len(ordered) >= 2:
            previous = to_float((periods[ordered[-2]] or {}).get("revenue_base"))
            current = to_float(latest.get("revenue_base"))
            if previous not in (None, 0) and current is not None:
                growth = round((current / previous - 1) * 100, 2)
        result.append({
            "name": peer.get("name") or peer.get("symbol"),
            "ticker": peer.get("symbol"),
            "pe": peer.get("pe"),
            "pb": peer.get("pb"),
            "ps": peer.get("ps"),
            "roe": latest.get("roe"),
            "net_margin": latest.get("net_margin"),
            "revenue_growth": growth,
            "market_cap_yi": None,
            "currency": (peer.get("financials") or {}).get("currency"),
            "source": peer.get("source"),
        })
    return result


def global_peers_enabled() -> bool:
    return os.getenv("COGNITRADE_UZI_DISABLE_GLOBAL_PEERS", "").strip().lower() not in {
        "1", "true", "yes", "on",
    }


__all__ = [
    "UZI_GLOBAL_PEER_SOURCE_COMMIT",
    "YahooFxProvider",
    "YahooGlobalPeerProvider",
    "apply_comparison_fx",
    "apply_yearly_fx",
    "build_global_peer_comparison",
    "calculate_peer_ratio",
    "fetch_global_peer_comparison",
    "global_peers_enabled",
    "global_peers_to_comps",
    "issuer_key",
    "normalize_yahoo_timeseries",
    "rank_global_candidates",
    "to_yahoo_symbol",
]
