"""Date-bounded industry, valuation and adjusted price observations for the UZI router."""

from __future__ import annotations

from datetime import date, timedelta
from typing import TypedDict, cast

from research_system.adapters.tushare.observations import (
    compact_date,
    has_data,
    select_visible_rows,
)
from research_system.adapters.tushare.queries import Rows
from research_system.adapters.tushare.session import DimensionQueries
from research_system.common.numbers import scaled_float, to_float
from research_system.common.timeutil import parse_date_prefix_iso

Row = dict[str, object]


class _ValuationPoint(TypedDict):
    date: str
    pe_ttm: float | None
    pb: float | None


class _ClientOptions(TypedDict):
    endpoint: str | None
    timeout: float
    source_id: str


def collect_industry(q: DimensionQueries, ticker: str) -> Row:
    # The API defaults to current members only. A historical date can belong
    # to an earlier classification, so query both generations before applying
    # the membership interval.
    members = [
        row
        for is_new in ("Y", "N")
        for row in q.rows(
            "index_member_all", ts_code=ticker, is_new=is_new, optional=True
        )
    ]
    boundary = q.target.strftime("%Y%m%d")
    candidates = [
        row
        for row in members
        if str(row.get("ts_code")) == ticker
        and compact_date(row.get("in_date"))
        and compact_date(row.get("in_date")) <= boundary
        and (not row.get("out_date") or compact_date(row.get("out_date")) > boundary)
    ]
    if not candidates:
        return {}
    row = max(candidates, key=lambda value: compact_date(value.get("in_date")))
    industry_code = row.get("l3_code") or row.get("l2_code") or row.get("l1_code")
    data: Row = {
        "industry": row.get("l3_name") or row.get("l2_name") or row.get("l1_name"),
        "industry_code": industry_code,
        "classification_version": "SW2021",
        "classification_membership": row,
        "_field_provenance": {
            "industry": {
                "origin": "direct",
                "source_interface": "index_member_all",
                "source_fields": [
                    "l3_name",
                    "l2_name",
                    "l1_name",
                    "in_date",
                    "out_date",
                ],
                "classification_system": "SW2021",
                "industry_code": industry_code,
                "as_of_date": q.target.isoformat(),
            }
        },
    }
    if industry_code:
        _add_industry_valuation(q, data, industry_code, boundary)
    return data


def _add_industry_valuation(
    q: DimensionQueries, data: Row, industry_code: object, boundary: str
) -> None:
    start = (q.target - timedelta(days=10)).strftime("%Y%m%d")
    observations = q.rows(
        "sw_daily",
        ts_code=industry_code,
        start_date=start,
        end_date=boundary,
        optional=True,
    )
    valuations = [
        value
        for value in select_visible_rows(observations, q.target, "trade_date")
        if value.get("ts_code") == industry_code
        and compact_date(value.get("trade_date")) >= start
    ]
    if not valuations:
        return
    latest = max(valuations, key=lambda value: cast(str, value["trade_date"]))
    observed = parse_date_prefix_iso(latest.get("trade_date"))
    basis: Row = {
        "classification_system": "SW2021",
        "industry_code": industry_code,
        "industry_name": latest.get("name") or data["industry"],
        "data_date": observed,
        "source_interface": "sw_daily",
    }
    data.update(
        industry_pe=to_float(latest.get("pe")),
        industry_pb=to_float(latest.get("pb")),
        industry_valuation_date=observed,
        industry_valuation_basis=basis,
    )
    provenance = cast(Row, data["_field_provenance"])
    for field, source_field in (("industry_pe", "pe"), ("industry_pb", "pb")):
        if data[field] is not None:
            provenance[field] = {
                "origin": "direct",
                "source_interface": "sw_daily",
                "source_fields": [source_field],
                **basis,
            }


def _percentile(values: list[float], current: float | None) -> float | None:
    if not values or current is None:
        return None
    return round(sum(value < current for value in values) / len(values) * 100, 4)


def collect_valuation(q: DimensionQueries, ticker: str) -> Row:
    from research_system.adapters.tushare.valuation import enrich_valuation

    start = q.target - timedelta(days=1826)
    rows = select_visible_rows(
        q.rows(
            "daily_basic",
            ts_code=ticker,
            start_date=start.strftime("%Y%m%d"),
            end_date=q.target.strftime("%Y%m%d"),
            paginate=True,
            optional=True,
        ),
        q.target,
        "trade_date",
    )
    rows = [
        row
        for row in rows
        if compact_date(row.get("trade_date")) >= start.strftime("%Y%m%d")
    ]
    rows = sorted(
        {row["trade_date"]: row for row in rows}.values(),
        key=lambda row: cast(str, row["trade_date"]),
    )
    # An unavailable PE/PB history must not suppress independently available
    # industry valuations or the income input for native DCF.
    latest = rows[-1] if rows else {}
    history: list[_ValuationPoint] = [
        {
            "date": parse_date_prefix_iso(r["trade_date"]),
            "pe_ttm": to_float(r.get("pe_ttm")),
            "pb": to_float(r.get("pb")),
        }
        for r in rows
    ]
    pe, pb = to_float(latest.get("pe_ttm")), to_float(latest.get("pb"))
    positive_pe = [
        r["pe_ttm"] for r in history if r["pe_ttm"] is not None and r["pe_ttm"] > 0
    ]
    positive_pb = [r["pb"] for r in history if r["pb"] is not None and r["pb"] > 0]
    pe_q, pb_q = _percentile(positive_pe, pe), _percentile(positive_pb, pb)
    industry = collect_industry(q, ticker)
    data: Row = {
        "pe": pe,
        "pb": pb,
        "pe_ttm": pe,
        "pe_basis": "TTM",
        "history": history,
        "pe_history": positive_pe,
        "pe_quantile": pe_q,
        "pb_quantile": pb_q,
        "percentiles": {"pe": pe_q, "pb": pb_q},
        "shares_outstanding": scaled_float(latest.get("total_share"), 10000),
        "query_window": {"start": start.isoformat(), "end": q.target.isoformat()},
        "_tushare_daily_basic": latest,
        **industry,
    }
    return enrich_valuation(q, ticker, data)


def collect_adapter_snapshot(
    dimension: str,
    ticker: str,
    token: str,
    endpoint: str | None,
    timeout: float,
    source_id: str,
    target: date,
) -> Row:
    kwargs: _ClientOptions = {
        "endpoint": endpoint,
        "timeout": timeout,
        "source_id": source_id,
    }
    if dimension == "1_financials":
        from research_system.adapters.tushare.fundamental import (
            TuShareFundamentalAdapter,
        )

        facts = TuShareFundamentalAdapter(token, **kwargs).get_fundamental_snapshot(
            symbol=ticker, as_of_date=target
        )
        return dict(cast(Row, facts["financial_data"]))
    if dimension == "2_kline":
        return _collect_adjusted_prices(token, kwargs, ticker, target)
    if dimension == "16_lhb":
        from research_system.adapters.tushare.lhb import TuShareLHBAdapter

        facts = TuShareLHBAdapter(token, **kwargs).get_lhb_snapshot(
            symbol=ticker, as_of_date=target
        )
        return facts
    return {}


def _collect_adjusted_prices(
    token: str, kwargs: _ClientOptions, ticker: str, target: date
) -> Row:
    from research_system.adapters.finance import finance
    from research_system.adapters.tushare.market import TuShareMarketAdapter

    parse_historical_facts = finance.dimensions.parse_historical_facts
    history = TuShareMarketAdapter(token, **kwargs).get_market_snapshot(
        symbol=ticker,
        start_date=(target - timedelta(days=550)).strftime("%Y%m%d"),
        end_date=target.strftime("%Y%m%d"),
        adjust="qfq",
    )
    from research_system.adapters.vendors.uzi_kline_projection import (
        rolling_price_changes,
    )

    data = parse_historical_facts("kline", {"history": history})
    data.update(rolling_price_changes(cast(Rows, history["bars"]), as_of_date=target))
    adjustment = cast(Row, history["price_adjustment"])
    provenance = cast(dict[str, Row], data.setdefault("_field_provenance", {}))
    _add_price_provenance(data, provenance, adjustment)
    data["query_window"] = {"start": history["start_date"], "end": history["end_date"]}
    if history.get("unadjusted_bars"):
        data["_unadjusted_ohlcv"] = history["unadjusted_bars"]
    return data


def _add_price_provenance(
    data: Row, provenance: dict[str, Row], adjustment: Row
) -> None:
    price_source = {
        "origin": "derived",
        "source_interface": "daily+adj_factor",
        "source_fields": [
            "daily.open",
            "daily.high",
            "daily.low",
            "daily.close",
            "daily.vol",
            "adj_factor.adj_factor",
        ],
        "adjustment": "qfq",
        "adjustment_anchor_date": adjustment["anchor_date"],
        "adjustment_anchor_factor": adjustment["anchor_factor"],
    }
    for field in ("ohlcv", "kline_daily"):
        provenance[field] = {**price_source, "method": adjustment["method"]}
    for field in (
        "indicators",
        "stage",
        "ma_align",
        "macd",
        "rsi",
        "ma5",
        "ma20",
        "ma60",
        "ma200",
        "candles_60d",
        "ma20_60d",
        "ma60_60d",
        "close_60d",
        "kline_stats",
    ):
        if has_data(data.get(field)):
            provenance[field] = {
                **price_source,
                "method": "pinned_uzi_kline_calculation_on_qfq_prices",
            }
    for field in ("price_change_1m", "price_change_3m"):
        if field in provenance:
            provenance[field] = {
                **price_source,
                **provenance[field],
                "source_interface": "daily+adj_factor",
            }
