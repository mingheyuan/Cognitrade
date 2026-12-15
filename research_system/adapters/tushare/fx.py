"""Calendar-year FX inputs from TuShare without changing the reporting currency.

Official schemas (checked 2026-10-04):
https://tushare.pro/document/2?doc_id=179 (fx_daily, GMT, 1,000-row cap)
https://tushare.pro/document/2?doc_id=178 (FXCM pairs; CNH is not CNY)
"""

from __future__ import annotations

import math
import re
from collections.abc import Iterable, Mapping
from datetime import UTC, date, datetime, timedelta
from typing import TYPE_CHECKING

from research_system.adapters.tushare.client import create_tushare_client
from research_system.adapters.tushare.queries import QUERY_ERRORS, record_query_failure
from research_system.common.numbers import to_positive_float
from research_system.common.timeutil import parse_date_prefix

if TYPE_CHECKING:
    from research_system.adapters.vendors.tushare_adapter_config import EndpointSettings
    from research_system.adapters.vendors.tushare_dimension_router import (
        DimensionQueries,
    )

_CURRENCY = re.compile(r"^[A-Z]{3}$")
_FX_PAIR = re.compile(r"[A-Z]{6}\.FXCM")
FxTrace = list[dict[str, object]]


class FxRates(dict[str, float]):
    """Keep native dict compatibility while carrying per-year derivation proof."""

    def __init__(
        self,
        values: Mapping[str, float] | None = None,
        *,
        metadata: Mapping[str, dict[str, object]] | None = None,
        trace: Iterable[dict[str, object]] | None = None,
    ) -> None:
        super().__init__(values if values is not None else ())
        self.metadata = dict(metadata) if metadata is not None else {}
        self.trace = list(trace) if trace is not None else []


def currencies(source_currency: str, base_currency: str) -> tuple[str, str]:
    source, base = str(source_currency or "").upper(), str(base_currency or "").upper()
    if not _CURRENCY.fullmatch(source) or not _CURRENCY.fullmatch(base):
        raise ValueError("currency must be a three-letter ISO-like code")
    return source, base


def fx_window(years: int = 6, as_of_date: date | str | None = None) -> tuple[date, date]:
    requested = (
        date.fromisoformat(str(as_of_date)[:10])
        if as_of_date is not None
        else datetime.now(UTC).date()
    )
    # A China-local as-of date ends before that same GMT daily bar closes.
    # Current requests also use completed days rather than an evolving bar.
    end = min(requested, datetime.now(UTC).date()) - timedelta(days=1)
    start = end - timedelta(days=max(2, min(int(years), 10)) * 366)
    return start, end


def _parse_quote_date(value: object) -> date | None:
    raw = parse_date_prefix(value)
    try:
        day = date.fromisoformat(f"{raw[:4]}-{raw[4:6]}-{raw[6:8]}")
    except ValueError:
        # A quote with an invalid date cannot contribute to a calendar year.
        day = None
    return day


def select_year_observation(
    rows: Iterable[Mapping[str, object]], pair: str, start: date, end: date, inverse: bool
) -> tuple[float, dict[str, object]] | None:
    points: dict[date, float] = {}
    invalid = 0
    for row in rows:
        day = _parse_quote_date(row.get("trade_date"))
        if (
            str(row.get("ts_code") or "").upper() != pair
            or day is None
            or not start <= day <= end
            or row.get("exchange")
            and str(row["exchange"]).upper() != "FXCM"
        ):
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
        "origin": "derived",
        "source_interface": "fx_daily",
        "source_fields": ["trade_date", "bid_close", "ask_close"],
        "method": "reciprocal_of_yearly_mean_bid_ask_close_midpoint"
        if inverse
        else "yearly_mean_bid_ask_close_midpoint",
        "pair": pair,
        "direction": "inverse" if inverse else "direct",
        "observed_start": min(points).isoformat(),
        "observed_date": max(points).isoformat(),
        "observation_count": len(points),
        "invalid_quote_count": invalid,
        "query_window": {"start": start.isoformat(), "end": end.isoformat()},
        "coverage_scope": "observed_completed_GMT_daily_quotes_in_calendar_year",
        "price_basis": "FXCM_bid_ask_close_midpoint_not_Yahoo_close",
    }


def _catalogue(query: DimensionQueries) -> set[str] | None:
    try:
        rows = query.rows(
            "fx_obasic", exchange="FXCM", classify="FX", fields="ts_code,classify,exchange"
        )
    except QUERY_ERRORS as exc:
        # The daily interface can still supply exact pairs if catalogue access is restricted.
        record_query_failure(exc)
        codes = set()
    else:
        codes = {
            code
            for row in rows
            if row.get("classify") == "FX"
            and row.get("exchange") == "FXCM"
            and _FX_PAIR.fullmatch(code := str(row.get("ts_code") or "").upper())
        }
    return codes or None


def _collect_years(
    query: DimensionQueries,
    provider: str,
    pair: str,
    inverse: bool,
    years: set[str],
    start: date,
    end: date,
    result: FxRates,
    attempts: FxTrace,
) -> None:
    for year in sorted(years - result.keys(), reverse=True):
        window_start = max(start, date(int(year), 1, 1))
        window_end = min(end, date(int(year), 12, 31))
        attempt: dict[str, object] = {
            "source_id": provider,
            "source_interface": "fx_daily",
            "pair": pair,
            "year": year,
            "query_window": {"start": window_start.isoformat(), "end": window_end.isoformat()},
        }
        try:
            rows = query.rows(
                "fx_daily",
                ts_code=pair,
                exchange="FXCM",
                fields="ts_code,trade_date,bid_close,ask_close,exchange",
                start_date=window_start.strftime("%Y%m%d"),
                end_date=window_end.strftime("%Y%m%d"),
                paginate=True,
            )
            observation = select_year_observation(rows, pair, window_start, window_end, inverse)
        except QUERY_ERRORS as exc:
            record_query_failure(exc)
            attempt.update(status="provider_unavailable", error_type=type(exc).__name__)
        else:
            if observation is None:
                attempt.update(status="data_gap", reason="no_unambiguous_valid_two_sided_quotes")
            else:
                rate, metadata = observation
                result[year] = rate
                result.metadata[year] = {
                    **metadata,
                    "provider": provider,
                    "latest_complete_gmt_date": end.isoformat(),
                }
                attempt.update(status="available", observation_count=metadata["observation_count"])
        attempts.append(attempt)


def _identity_rates(years: set[str], end: date) -> FxRates:
    return FxRates(
        dict.fromkeys(years, 1.0),
        metadata={
            year: {
                "origin": "derived",
                "method": "same_currency_identity",
                "provider": "identity",
                "source_interface": "identity",
                "observed_date": end.isoformat(),
                "coverage_scope": "same_currency_no_conversion",
            }
            for year in years
        },
    )


def collect_preferred_fx_rates(
    source_currency: str,
    base_currency: str = "USD",
    years: int = 6,
    *,
    settings: EndpointSettings | None = None,
    as_of_date: date | str | None = None,
    trace: FxTrace | None = None,
    deadline: float | None = None,
) -> FxRates:
    """Query proxy, then official, filling only missing years in a single pair.

    One year is a pagination window. No cross-rate triangulation or currency
    alias (especially CNH→CNY) is used. A failed page invalidates that year and
    lets the next direction/provider try it; successful other years survive.
    """
    from research_system.adapters.vendors.tushare_dimension_router import (
        DimensionQueries,
    )
    from research_system.configuration import Settings

    source, base = currencies(source_currency, base_currency)
    start, end = fx_window(years, as_of_date)
    years_needed = {str(year) for year in range(start.year, end.year + 1)}
    attempts = trace if trace is not None else []
    if source == base:
        return _identity_rates(years_needed, end)
    result = FxRates()
    settings = settings or Settings.from_env()
    endpoints = [
        ("tushare_proxy", settings.tushare_proxy_token, settings.tushare_proxy_url),
        ("tushare", settings.tushare_token, None),
    ]
    for provider, token, endpoint in endpoints:
        if not token or provider == "tushare_proxy" and not endpoint:
            continue
        try:
            client = create_tushare_client(
                token,
                endpoint=endpoint,
                timeout=settings.tushare_request_timeout_seconds,
                source_id=provider,
            )
            query = DimensionQueries(client, end)
            if deadline is not None:
                query.deadline = min(query.deadline, float(deadline))
        except QUERY_ERRORS as exc:
            record_query_failure(exc)
            attempts.append(
                {
                    "source_id": provider,
                    "source_interface": "fx_daily",
                    "status": "provider_unavailable",
                    "error_type": type(exc).__name__,
                }
            )
            continue
        known_pairs = _catalogue(query)
        for inverse in (False, True):
            pair = f"{base}{source}.FXCM" if inverse else f"{source}{base}.FXCM"
            if known_pairs is not None and pair not in known_pairs:
                attempts.append(
                    {
                        "source_id": provider,
                        "source_interface": "fx_obasic",
                        "pair": pair,
                        "status": "not_supported",
                        "reason": "exact_currency_pair_not_in_fx_catalogue",
                    }
                )
                continue
            _collect_years(query, provider, pair, inverse, years_needed, start, end, result, attempts)
            if years_needed <= result.keys():
                break
        if years_needed <= result.keys():
            break
    result.trace = list(attempts)
    return result
