"""Calendar-year FX inputs from TuShare without changing the reporting currency.

Official schemas (checked 2026-10-04):
https://tushare.pro/document/2?doc_id=179 (fx_daily, GMT, 1,000-row cap)
https://tushare.pro/document/2?doc_id=178 (FXCM pairs; CNH is not CNY)
"""
from __future__ import annotations

from datetime import date, datetime, timedelta, timezone
import math
import re
from typing import Any

from .tushare_client import create_tushare_client

from research_system.adapters.tushare.queries import QUERY_ERRORS, record_query_failure
from research_system.common.numbers import to_positive_float

_CURRENCY = re.compile(r"^[A-Z]{3}$")


class FxRates(dict):
    """Keep native dict compatibility while carrying per-year derivation proof."""
    def __init__(self, values=None, *, metadata=None, trace=None):
        super().__init__(values or {})
        self.metadata = dict(metadata or {})
        self.trace = list(trace or [])


def currencies(source_currency, base_currency):
    source, base = str(source_currency or "").upper(), str(base_currency or "").upper()
    if not _CURRENCY.fullmatch(source) or not _CURRENCY.fullmatch(base):
        raise ValueError("currency must be a three-letter ISO-like code")
    return source, base


def fx_window(years=6, as_of_date=None):
    requested = date.fromisoformat(str(as_of_date)[:10]) if as_of_date is not None else datetime.now(timezone.utc).date()
    # A China-local as-of date ends before that same GMT daily bar closes.
    # Current requests also use completed days rather than an evolving bar.
    end = min(requested, datetime.now(timezone.utc).date()) - timedelta(days=1)
    start = end - timedelta(days=max(2, min(int(years), 10)) * 366)
    return start, end


def _record_date(value):
    raw = str(value or "").replace("-", "")[:8]
    try:
        return date.fromisoformat(f"{raw[:4]}-{raw[4:6]}-{raw[6:8]}")
    except ValueError:
        return None


def select_year_observation(rows, pair, start, end, inverse):
    points = {}
    invalid = 0
    for row in rows:
        day = _record_date(row.get("trade_date"))
        if (str(row.get("ts_code") or "").upper() != pair or day is None or not start <= day <= end
                or row.get("exchange") and str(row["exchange"]).upper() != "FXCM"):
            continue
        bid, ask = to_positive_float(row.get("bid_close")), to_positive_float(row.get("ask_close"))
        if bid is None or ask is None or ask < bid:
            invalid += 1
            continue
        midpoint = (bid + ask) / 2
        if day in points and points[day] != midpoint:
            # Conflicting daily bars cannot be resolved by server row order.
            return None
        points[day] = midpoint
    if not points:
        return None
    mean = math.fsum(points.values()) / len(points)
    # Preserve native UZI's inverse-of-yearly-mean convention. It is different
    # from the yearly mean of each day's inverse, so record the method clearly.
    rate = 1 / mean if inverse else mean
    if not math.isfinite(rate) or round(rate, 8) <= 0:
        return None
    return round(rate, 8), {
        "origin": "derived", "source_interface": "fx_daily",
        "source_fields": ["trade_date", "bid_close", "ask_close"],
        "method": "reciprocal_of_yearly_mean_bid_ask_close_midpoint" if inverse else "yearly_mean_bid_ask_close_midpoint",
        "pair": pair, "direction": "inverse" if inverse else "direct",
        "observed_start": min(points).isoformat(), "observed_date": max(points).isoformat(),
        "observation_count": len(points), "invalid_quote_count": invalid,
        "query_window": {"start": start.isoformat(), "end": end.isoformat()},
        "coverage_scope": "observed_completed_GMT_daily_quotes_in_calendar_year",
        "price_basis": "FXCM_bid_ask_close_midpoint_not_Yahoo_close",
    }


def collect_preferred_fx_rates(source_currency, base_currency="USD", years=6, *,
                               settings=None, as_of_date=None, trace=None, deadline=None):
    """Query proxy, then official, filling only missing years in a single pair.

    One year is a pagination window. No cross-rate triangulation or currency
    alias (especially CNH→CNY) is used. A failed page invalidates that year and
    lets the next direction/provider try it; successful other years survive.
    """
    from research_system.runtime.platform.settings import Settings

    from .tushare_dimension_router import DimensionQueries

    source, base = currencies(source_currency, base_currency)
    start, end = fx_window(years, as_of_date)
    years_needed = {str(year) for year in range(start.year, end.year + 1)}
    attempts = trace if trace is not None else []
    result = FxRates()
    if source == base:
        return FxRates({year: 1.0 for year in years_needed}, metadata={year: {
            "origin": "derived", "method": "same_currency_identity", "provider": "identity",
            "source_interface": "identity", "observed_date": end.isoformat(),
            "coverage_scope": "same_currency_no_conversion",
        } for year in years_needed})
    settings = settings or Settings.from_env()
    endpoints = [("tushare_proxy", settings.tushare_proxy_token, settings.tushare_proxy_url),
                 ("tushare", settings.tushare_token, None)]
    for provider, token, endpoint in endpoints:
        if not token or provider == "tushare_proxy" and not endpoint:
            continue
        try:
            client = create_tushare_client(token, endpoint=endpoint,
                timeout=settings.tushare_request_timeout_seconds, source_id=provider)
            query = DimensionQueries(client, end)
            if deadline is not None:
                query.deadline = min(query.deadline, float(deadline))
        except QUERY_ERRORS as exc:
            record_query_failure(exc)
            attempts.append({"source_id": provider, "source_interface": "fx_daily", "status": "provider_unavailable",
                             "error_type": type(exc).__name__})
            continue
        known_pairs = None
        try:
            catalogue = query.rows("fx_obasic", exchange="FXCM", classify="FX",
                                   fields="ts_code,classify,exchange")
            codes = {str(row.get("ts_code") or "").upper() for row in catalogue
                     if row.get("classify") == "FX" and row.get("exchange") == "FXCM"
                     and re.fullmatch(r"[A-Z]{6}\.FXCM", str(row.get("ts_code") or "").upper())}
            if codes:
                known_pairs = codes
        except QUERY_ERRORS as exc:
            # A restricted catalogue must not block an independently available
            # documented daily interface. Try exact pairs; never use aliases.
            record_query_failure(exc)
        for inverse in (False, True):
            pair = f"{base}{source}.FXCM" if inverse else f"{source}{base}.FXCM"
            if known_pairs is not None and pair not in known_pairs:
                attempts.append({"source_id": provider, "source_interface": "fx_obasic", "pair": pair,
                                 "status": "not_supported", "reason": "exact_currency_pair_not_in_fx_catalogue"})
                continue
            for year in sorted(years_needed - result.keys(), reverse=True):
                window_start = max(start, date(int(year), 1, 1))
                window_end = min(end, date(int(year), 12, 31))
                attempt: dict[str, Any] = {"source_id": provider, "source_interface": "fx_daily", "pair": pair,
                    "year": year, "query_window": {"start": window_start.isoformat(), "end": window_end.isoformat()}}
                try:
                    rows = query.rows("fx_daily", ts_code=pair, exchange="FXCM",
                        fields="ts_code,trade_date,bid_close,ask_close,exchange",
                        start_date=window_start.strftime("%Y%m%d"), end_date=window_end.strftime("%Y%m%d"),
                        paginate=True)
                    observation = select_year_observation(rows, pair, window_start, window_end, inverse)
                except QUERY_ERRORS as exc:
                    record_query_failure(exc)
                    attempt.update(status="provider_unavailable", error_type=type(exc).__name__)
                    attempts.append(attempt)
                    continue
                if observation is None:
                    attempt.update(status="data_gap", reason="no_unambiguous_valid_two_sided_quotes")
                else:
                    rate, metadata = observation
                    result[year] = rate
                    result.metadata[year] = {**metadata, "provider": provider,
                                            "latest_complete_gmt_date": end.isoformat()}
                    attempt.update(status="available", observation_count=metadata["observation_count"])
                attempts.append(attempt)
            if years_needed <= result.keys():
                break
        if years_needed <= result.keys():
            break
    result.trace = list(attempts)
    return result
