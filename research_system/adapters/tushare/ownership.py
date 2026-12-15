"""Collect dated controller, executive and fund disclosures from the same client."""

from __future__ import annotations

from collections.abc import Callable
from datetime import timedelta
from typing import cast

from research_system.adapters.tushare.observations import (
    compact_date,
    select_visible_rows,
)
from research_system.adapters.tushare.queries import Rows
from research_system.adapters.tushare.session import DimensionQueries
from research_system.common.numbers import to_float
from research_system.common.timeutil import parse_date_prefix_iso

Row = dict[str, object]


def _controller_disclosures(q: DimensionQueries, ticker: str) -> Row:
    from research_system.adapters.vendors.controller_pledge import (
        derive_controller_pledge,
    )

    # Shareholder disclosures supply personal ratios. Company statistics may
    # separately prove/infer a no-outstanding status, never a personal ratio.
    before_basic = len(q.errors)
    basic = q.rows(
        "stock_basic",
        ts_code=ticker,
        fields="ts_code,name,act_name,act_ent_type",
        optional=True,
    )
    basic_status = "failed" if len(q.errors) > before_basic else "success"
    before_detail = len(q.errors)
    details = q.rows(
        "pledge_detail",
        ts_code=ticker,
        end_date=q.target.strftime("%Y%m%d"),
        optional=True,
        paginate=True,
    )
    detail_status = "failed" if len(q.errors) > before_detail else "success"
    derive: Callable[..., Row] = derive_controller_pledge
    data = derive(basic, details, ticker=ticker, cutoff=q.target)
    from research_system.adapters.tushare.pledge import enrich_pledge_status

    data = enrich_pledge_status(q, ticker, data, detail_query_status=detail_status)
    coverage = cast(Row, data["controller_pledge_coverage"])
    coverage["basic_query_status"] = basic_status
    if basic_status == "failed" and not data.get("pledge"):
        coverage.update(
            status="missing",
            status_category="query_failed",
            reason="controller_identity_query_failed",
        )
        coverage["failed_queries"] = sorted(
            set(cast(list[str], coverage.get("failed_queries", []))) | {"stock_basic"}
        )
    return data


def _parse_ownership_changes(q: DimensionQueries, ticker: str) -> Row:
    start = (q.target - timedelta(days=365)).strftime("%Y%m%d")
    before_trades = len(q.errors)
    raw_trades = select_visible_rows(
        q.rows(
            "stk_holdertrade",
            ts_code=ticker,
            start_date=start,
            end_date=q.target.strftime("%Y%m%d"),
            paginate=True,
            optional=True,
        ),
        q.target,
        "ann_date",
    )
    trades_status = "failed" if len(q.errors) > before_trades else "success"
    raw_trades = [
        row for row in raw_trades if compact_date(row.get("ann_date")) >= start
    ]
    raw_trades = list({repr(sorted(row.items())): row for row in raw_trades}.values())
    executive_trades = [
        row
        for row in raw_trades
        if str(row.get("holder_type") or "").strip().upper() == "G"
    ]
    in_vol = sum(
        to_float(row.get("change_vol")) or 0.0
        for row in executive_trades
        if str(row.get("in_de") or "").upper() == "IN"
    )
    de_vol = sum(
        to_float(row.get("change_vol")) or 0.0
        for row in executive_trades
        if str(row.get("in_de") or "").upper() == "DE"
    )
    net_direction = (
        ("net_buy" if in_vol > de_vol else "net_sell" if de_vol > in_vol else "neutral")
        if executive_trades
        else "no_executive_trades"
    )
    return {
        "ownership_changes": raw_trades,
        "insider_trades_1y": executive_trades,
        "insider_trades_coverage": {
            "policy": "executive_holder_type_g_v1",
            "source_interface": "stk_holdertrade",
            "filter": "holder_type == 'G'",
            "start": parse_date_prefix_iso(start),
            "end": q.target.isoformat(),
            "query_status": trades_status,
            "total_holder_trades_count": len(raw_trades),
            "executive_trades_count": len(executive_trades),
            "non_executive_excluded_count": len(raw_trades) - len(executive_trades),
            "executive_in_vol": in_vol,
            "executive_de_vol": de_vol,
            "net_direction": net_direction,
        },
    }


def collect_governance(q: DimensionQueries, ticker: str, historical: bool) -> Row:
    data = _controller_disclosures(q, ticker)
    data.update(_parse_ownership_changes(q, ticker))
    from research_system.adapters.tushare.research import enrich_governance

    return enrich_governance(q, ticker, historical, data)


def collect_fund_holders(
    q: DimensionQueries, ticker: str, historical: bool = False
) -> Row:
    bound = q.target.strftime("%Y%m%d")
    quarters = sorted(
        (
            f"{year}{suffix}"
            for year in range(q.target.year - 1, q.target.year + 1)
            for suffix in ("0331", "0630", "0930", "1231")
            if f"{year}{suffix}" <= bound
        ),
        reverse=True,
    )
    holdings: Rows = []
    for quarter in quarters[:3]:
        rows = q.rows("fund_portfolio", symbol=ticker, period=quarter, paginate=True)
        holdings = [
            row
            for row in select_visible_rows(rows, q.target, "end_date", published=True)
            if str(row.get("symbol")) == ticker
        ]
        if holdings:
            break
    if not holdings:
        return {}
    period = max(str(row["end_date"]) for row in holdings)
    holdings = [row for row in holdings if str(row["end_date"]) == period]
    holdings = _parse_fund_rows(holdings)
    data: Row = {
        "reporting_period": parse_date_prefix_iso(period),
        "total_funds_holding": len(holdings),
        "funds": [_parse_fund_position(row) for row in holdings],
        "holdings_scope": "all reported funds, active/passive classification not established",
        "fund_portfolio_raw": holdings,
    }
    from research_system.adapters.tushare.fund_holders import enrich_fund_holders

    return enrich_fund_holders(q, ticker, data, historical=historical)


def _parse_fund_rows(holdings: Rows) -> Rows:
    return list(
        {
            str(row.get("ts_code")): row
            for row in sorted(holdings, key=lambda row: str(row.get("ann_date") or ""))
        }.values()
    )


def _parse_fund_position(row: Row) -> Row:
    # Raw holdings include passive funds. Do not label them an active Top100 or
    # fabricate manager/NAV statistics without those independent source queries.
    return {
        "fund_code": str(row.get("ts_code") or ""),
        "holding_value": to_float(row.get("mkv")),
        "holding_amount": to_float(row.get("amount")),
        "position_pct": to_float(row.get("stk_mkv_ratio")),
        "reporting_period": parse_date_prefix_iso(row.get("end_date")),
        "ann_date": parse_date_prefix_iso(row.get("ann_date")),
    }
