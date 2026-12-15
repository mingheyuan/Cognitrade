"""Documented TuShare capital facts with explicit disclosure and coverage bounds."""

from __future__ import annotations

from collections.abc import Callable, Mapping
from contextlib import AbstractContextManager
from dataclasses import dataclass, field
from datetime import date, timedelta
from typing import Protocol, TypedDict, cast

from research_system.adapters.tushare.queries import (
    Rows,
    RowSource,
    query_rows,
    record_query_failure,
)
from research_system.adapters.vendors.institutional_query_budget import (
    institutional_query_budget,
    read_fund_period,
)
from research_system.adapters.vendors.tushare_dimension_router import has_data
from research_system.common.numbers import to_float
from research_system.common.timeutil import parse_calendar_key, parse_date_prefix_iso
from research_system.contracts.providers import ProviderError


def _read(q: RowSource, api: str, **params: object) -> tuple[Rows, bool]:
    try:
        rows = query_rows(q, api, **params)
    except ProviderError as exc:
        record_query_failure(exc)
        return [], False
    return rows, True


def _announced(row: Mapping[str, object], cutoff: str) -> bool:
    dates = [
        parse_calendar_key(row[key])
        for key in ("ann_date", "f_ann_date")
        if row.get(key)
    ]
    return bool(dates) and all(dates) and max(dates) <= cutoff


def _quarters(target: date) -> list[str]:
    periods = [
        f"{year}{suffix}"
        for year in range(target.year - 3, target.year + 1)
        for suffix in ("0331", "0630", "0930", "1231")
    ]
    return sorted((p for p in periods if p <= target.strftime("%Y%m%d")), reverse=True)[
        :8
    ]


def _provenance(
    api: str,
    fields: list[str],
    observed_date: str,
    scope: str,
    method: str | None = None,
) -> dict[str, object]:
    result: dict[str, object] = {
        "origin": "derived" if method else "direct",
        "source_interface": api,
        "source_fields": fields,
        "observed_date": observed_date,
        "coverage_scope": scope,
    }
    if method:
        result["method"] = method
    return result


class CapitalQueries(RowSource, Protocol):
    target: date
    institutional_coverage: dict[str, object]


class _Holding(TypedDict):
    trade_date: str
    vol: float | None
    ratio_pct: float | None
    exchange: object
    code: object


class _Period(TypedDict):
    period: str
    label: str
    fund_pct: float
    reported_fund_codes: int
    latest_announcement: str


@dataclass
class _Facts:
    result: dict[str, object]
    provenance: dict[str, object] = field(default_factory=dict)

    def put(self, field: str, value: object, source: dict[str, object]) -> None:
        if has_data(value) and not has_data(self.result.get(field)):
            self.result[field] = value
            self.provenance[field] = source


def _status(observed: bool, success: bool) -> str:
    if observed:
        return "observed"
    return "empty_or_unpublished" if success else "request_failed"


def _collect_ranked_days(
    q: CapitalQueries, ticker: str, facts: _Facts, recent_start: str, end: str
) -> str:
    rows, north_ok = _read(
        q, "hsgt_top10", ts_code=ticker, start_date=recent_start, end_date=end
    )
    by_market: dict[tuple[str, str], dict[str, object]] = {}
    for row in rows:
        if row.get("ts_code") == ticker:
            day = parse_calendar_key(row.get("trade_date"))
            if recent_start <= day <= end:
                by_market[day, str(row.get("market_type"))] = row
    north = [by_market[key] for key in sorted(by_market, key=lambda k: k[0])]
    if north:
        facts.put(
            "northbound_top10",
            {
                "records": north,
                "coverage_scope": "top10_turnover_ranked_stock_days_only",
                "observed_start": parse_date_prefix_iso(north[0]["trade_date"]),
                "observed_end": parse_date_prefix_iso(north[-1]["trade_date"]),
                "missing_dates_mean": "not_observed_not_zero_flow",
            },
            _provenance(
                "hsgt_top10",
                ["rank", "trade_date", "buy", "sell", "net_amount"],
                parse_date_prefix_iso(north[-1]["trade_date"]),
                "top10_turnover_ranked_stock_days_only",
            ),
        )
    return _status(bool(north), north_ok)


def _parse_holding(
    row: dict[str, object], ticker: str, hk_start: str, end: str, target: date
) -> _Holding | None:
    if row.get("ts_code") != ticker:
        return None
    day_str = parse_calendar_key(row.get("trade_date"))
    if not hk_start <= day_str <= end:
        return None
    row_day = date.fromisoformat(day_str)
    # Apply conservative 10-calendar-day post-quarter disclosure buffer for
    # post-reform quarterly snapshots so historical PIT never leaks ahead.
    if row_day > date(2024, 8, 19) and row_day + timedelta(days=10) > target:
        return None
    vol = to_float(row.get("vol"))
    ratio = to_float(row.get("ratio"))
    if vol is None and ratio is None:
        return None
    return {
        "trade_date": parse_date_prefix_iso(day_str),
        "vol": vol,
        "ratio_pct": ratio,
        "exchange": row.get("exchange"),
        "code": row.get("code"),
    }


def _describe_holdings(hk_visible: list[_Holding], facts: _Facts) -> None:
    latest_hk = hk_visible[-1]
    prev_hk = hk_visible[-2] if len(hk_visible) >= 2 else None
    qoq_vol = (
        latest_hk["vol"] - prev_hk["vol"]
        if prev_hk and latest_hk["vol"] is not None and prev_hk["vol"] is not None
        else None
    )
    qoq_ratio = (
        round(latest_hk["ratio_pct"] - prev_hk["ratio_pct"], 4)
        if prev_hk
        and latest_hk["ratio_pct"] is not None
        and prev_hk["ratio_pct"] is not None
        else None
    )
    if qoq_vol is None:
        trend = "单期观测"
    elif qoq_vol > 0:
        trend = "季度增持"
    elif qoq_vol < 0:
        trend = "季度减持"
    else:
        trend = "季度持平"
    northbound_payload = {
        "cadence": "quarterly_hkex_disclosure",
        "basis": "hkex_quarterly_northbound_holdings_post_2024_reform",
        "disclosure_rule_note": "沪深港通日度持股明细已于2024年8月停止披露，改为港交所季度持股明细口径（季末后第5个港股交易日公布，历史补采按10个自然日保守截断）",
        "latest_period": latest_hk["trade_date"],
        "latest_vol": latest_hk["vol"],
        "latest_ratio_pct": latest_hk["ratio_pct"],
        "prev_period": prev_hk["trade_date"] if prev_hk else None,
        "qoq_vol_change": qoq_vol,
        "qoq_ratio_change_pct": qoq_ratio,
        "trend": trend,
        "quarters": hk_visible[-8:],
    }
    facts.put(
        "northbound",
        northbound_payload,
        _provenance(
            "hk_hold",
            ["trade_date", "vol", "ratio", "exchange"],
            latest_hk["trade_date"],
            "quarterly_hkex_northbound_holdings",
            "hkex_quarterly_holdings_and_qoq_change",
        ),
    )


def _collect_northbound(
    q: CapitalQueries, ticker: str, facts: _Facts, end: str, ranked_status: str
) -> dict[str, object]:
    hk_start = (q.target - timedelta(days=560)).strftime("%Y%m%d")
    rows, hk_ok = _read(q, "hk_hold", ts_code=ticker, start_date=hk_start, end_date=end)
    by_date: dict[str, _Holding] = {}
    for row in rows:
        holding = _parse_holding(row, ticker, hk_start, end, q.target)
        if holding is not None:
            by_date[holding["trade_date"]] = holding
    hk_visible = [by_date[day] for day in sorted(by_date)]
    if hk_visible:
        _describe_holdings(hk_visible, facts)
    return {
        "status": "observed_quarterly"
        if hk_visible
        else ("empty_or_unpublished" if hk_ok else "request_failed"),
        "cadence": "quarterly_hkex_disclosure",
        "source_interface": "hk_hold",
        "latest_period": hk_visible[-1]["trade_date"] if hk_visible else None,
        "quarters_count": len(hk_visible),
        "pit_disclosure_buffer_days": 10,
        "top10_query_status": ranked_status,
    }


def _collect_holders(
    q: CapitalQueries, ticker: str, facts: _Facts, end: str
) -> dict[str, object]:
    history_start = (q.target - timedelta(days=900)).strftime("%Y%m%d")
    holders, holders_ok = _read(
        q, "top10_floatholders", ts_code=ticker, start_date=history_start, end_date=end
    )
    holders = [
        r
        for r in holders
        if r.get("ts_code") == ticker
        and "" < parse_calendar_key(r.get("end_date")) <= end
        and _announced(r, end)
    ]
    # Keep the latest version known at cutoff for each reported holder/period.
    holders = list(
        {
            (parse_calendar_key(r["end_date"]), str(r.get("holder_name"))): r
            for r in sorted(
                holders,
                key=lambda r: parse_calendar_key(
                    r.get("f_ann_date") or r.get("ann_date")
                ),
            )
        }.values()
    )
    holders.sort(
        key=lambda r: (parse_calendar_key(r["end_date"]), str(r.get("holder_name"))),
        reverse=True,
    )
    if holders:
        observed = parse_date_prefix_iso(
            max(
                parse_calendar_key(r.get("f_ann_date") or r["ann_date"])
                for r in holders
            )
        )
        facts.put(
            "top10_float_holders",
            holders,
            _provenance(
                "top10_floatholders",
                [
                    "holder_name",
                    "holder_type",
                    "hold_amount",
                    "hold_float_ratio",
                    "ann_date",
                    "end_date",
                ],
                observed,
                "reported_top10_float_holders_not_all_institutions",
            ),
        )
        custody = [r for r in holders if "香港中央结算" in str(r.get("holder_name"))]
        if custody:
            facts.put(
                "northbound_custody_holdings",
                {
                    "records": custody,
                    "coverage_scope": "reported_top10_hk_clearing_custody_only",
                },
                _provenance(
                    "top10_floatholders",
                    [
                        "holder_name",
                        "hold_amount",
                        "hold_float_ratio",
                        "end_date",
                        "ann_date",
                    ],
                    observed,
                    "quarterly_custody_position_not_daily_northbound_flow",
                ),
            )
    return {"status": _status(bool(holders), holders_ok)}


def _collect_blocks(
    q: CapitalQueries, ticker: str, facts: _Facts, recent_start: str, end: str
) -> dict[str, object]:
    blocks, blocks_ok = _read(
        q,
        "block_trade",
        ts_code=ticker,
        start_date=recent_start,
        end_date=end,
        paginate=True,
    )
    blocks = [
        r
        for r in blocks
        if r.get("ts_code") == ticker
        and recent_start <= parse_calendar_key(r.get("trade_date")) <= end
    ]
    blocks.sort(key=lambda r: parse_calendar_key(r["trade_date"]), reverse=True)
    if blocks:
        # Official vol is 10,000 shares. Keep raw API amount unchanged; do not
        # turn its undocumented unit into CNY or conflate trade price/discount.
        records = [
            {
                **r,
                "交易日期": parse_date_prefix_iso(r["trade_date"]),
                "证券代码": ticker.split(".", maxsplit=1)[0],
                "成交价": to_float(r.get("price")),
                "volume_unit": "10000_shares",
            }
            for r in blocks[:20]
        ]
        facts.put(
            "block_trades_recent",
            records,
            _provenance(
                "block_trade",
                ["trade_date", "price", "vol", "amount", "buyer", "seller"],
                parse_date_prefix_iso(blocks[0]["trade_date"]),
                "observed_stock_block_trades_60_calendar_days_latest20",
            ),
        )
    return {"status": _status(bool(blocks), blocks_ok)}


def _collect_unlocks(
    q: CapitalQueries, ticker: str, facts: _Facts, end: str
) -> dict[str, object]:
    # Future scheduled events are allowed only if their announcement was known
    # at the requested cutoff. A future event date is not a publication date.
    unlock_start = (q.target - timedelta(days=365)).strftime("%Y%m%d")
    unlock_end = (q.target + timedelta(days=365)).strftime("%Y%m%d")
    unlocks, unlock_ok = _read(
        q, "share_float", ts_code=ticker, start_date=unlock_start, end_date=unlock_end
    )
    if len(unlocks) >= 6000:
        unlocks, unlock_ok = [], False
    unlocks = [
        r
        for r in unlocks
        if r.get("ts_code") == ticker
        and unlock_start <= parse_calendar_key(r.get("float_date")) <= unlock_end
        and _announced(r, end)
    ]
    unlocks = list(
        {
            (
                parse_calendar_key(r["float_date"]),
                str(r.get("holder_name")),
                str(r.get("share_type")),
            ): r
            for r in sorted(unlocks, key=lambda r: parse_calendar_key(r["ann_date"]))
        }.values()
    )
    unlocks.sort(key=lambda r: parse_calendar_key(r["float_date"]))
    if unlocks:
        normalized = [
            {
                **r,
                "解禁日期": parse_date_prefix_iso(r["float_date"]),
                "公告日期": parse_date_prefix_iso(r["ann_date"]),
                "解禁股份数量": to_float(r.get("float_share")),
                "share_unit": "shares",
            }
            for r in unlocks
        ]
        past = [r for r in normalized if parse_calendar_key(r["float_date"]) <= end]
        future = [r for r in normalized if parse_calendar_key(r["float_date"]) > end]
        meta = _provenance(
            "share_float",
            ["ann_date", "float_date", "float_share", "float_ratio", "holder_name"],
            parse_date_prefix_iso(
                max(parse_calendar_key(r["ann_date"]) for r in unlocks)
            ),
            "cutoff_visible_disclosed_unlock_events",
        )
        facts.put("unlock_recent", past, meta)
        facts.put("unlock_announced_schedule", future, meta)
    return {
        "status": "not_equivalent",
        "reason": "share_float_has_shares_not_native_timeline_market_value_cny_100m",
        "shares_query_status": _status(bool(unlocks), unlock_ok),
    }


def _visible_funds(rows: Rows, ticker: str, period: str, end: str) -> Rows:
    rows = [
        r
        for r in rows
        if r.get("symbol") == ticker
        and parse_calendar_key(r.get("end_date")) == period
        and r.get("ts_code")
        and _announced(r, end)
    ]
    # Quarterly and half/yearly reports may duplicate the same fund/stock.
    return list(
        {
            r["ts_code"]: r
            for r in sorted(rows, key=lambda r: parse_calendar_key(r["ann_date"]))
        }.values()
    )


def _fund_percentage(rows: Rows) -> float | None:
    values: list[float] = []
    for row in rows:
        value = to_float(row.get("stk_float_ratio"))
        if value is None or value < 0:
            return None
        values.append(value)
    if not values:
        return None
    total = sum(values)
    return total if total <= 100 else None


def _add_history(facts: _Facts, fund_rows: Rows, periods: list[_Period]) -> None:
    if fund_rows:
        facts.put(
            "institutional_fund_holdings",
            fund_rows,
            _provenance(
                "fund_portfolio",
                [
                    "ts_code",
                    "symbol",
                    "end_date",
                    "ann_date",
                    "amount",
                    "stk_float_ratio",
                ],
                parse_date_prefix_iso(
                    max(parse_calendar_key(r["ann_date"]) for r in fund_rows)
                ),
                "reported_public_fund_codes_only",
            ),
        )
    if periods:
        # QFII/social-security are not provided by fund_portfolio. Omit those
        # arrays instead of filling them with the native fetcher's fake zeroes.
        history = {
            "quarters": [r["label"] for r in periods],
            "fund": [r["fund_pct"] for r in periods],
            "periods": [parse_date_prefix_iso(r["period"]) for r in periods],
            "unit": "percent_of_float_shares",
            "coverage_scope": "cutoff_visible_public_fund_reports_by_fund_code",
            "period_observations": periods,
        }
        facts.put(
            "institutional_history",
            history,
            _provenance(
                "fund_portfolio",
                ["ts_code", "symbol", "end_date", "ann_date", "stk_float_ratio"],
                parse_date_prefix_iso(max(r["latest_announcement"] for r in periods)),
                "public_fund_reports; qfii_and_social_security_not_provided",
                "sum_float_share_pct_per_period_after_latest_known_fund_code_dedup",
            ),
        )


def _collect_funds(
    q: CapitalQueries, ticker: str, facts: _Facts, end: str
) -> dict[str, object]:
    periods: list[_Period] = []
    fund_rows: Rows = []
    missing_periods: list[dict[str, object]] = []
    period_queries: list[dict[str, object]] = []
    reserve: Callable[[CapitalQueries], AbstractContextManager[dict[str, object]]] = (
        institutional_query_budget
    )
    read: Callable[[CapitalQueries, str, str], tuple[Rows, dict[str, object]]] = (
        read_fund_period
    )
    requested = _quarters(q.target)
    with reserve(q) as query_budget:
        for period in requested:
            raw, query = read(q, ticker, period)
            period_queries.append(query)
            rows = _visible_funds(raw, ticker, period, end)
            query["visible_fund_codes"] = len(rows)
            if query["status"] == "query_success":
                query["status"] = "observed" if rows else "no_cutoff_visible_data"
            fund_rows.extend(rows)
            total = _fund_percentage(rows)
            if total is None:
                if rows:
                    query["status"] = "ratio_missing_or_ambiguous"
                missing_periods.append(
                    {"period": parse_date_prefix_iso(period), "reason": query["status"]}
                )
                continue
            periods.append(
                {
                    "period": period,
                    "label": f"{period[2:4]}Q{int(period[4:6]) // 3}",
                    "fund_pct": total,
                    "reported_fund_codes": len(rows),
                    "latest_announcement": max(
                        parse_calendar_key(r["ann_date"]) for r in rows
                    ),
                }
            )
    periods.sort(key=lambda r: r["period"])
    _add_history(facts, fund_rows, periods)
    return {
        **query_budget,
        "period_queries": period_queries,
        "publication_cutoff": q.target.isoformat(),
        "requested_periods": [parse_date_prefix_iso(p) for p in requested],
        "observed_fund_periods": [parse_date_prefix_iso(r["period"]) for r in periods],
        "missing_fund_periods": missing_periods,
        "qfii_reason": "no_equivalent_full_holdings_api_verified",
        "shehui_reason": "no_equivalent_full_holdings_api_verified",
    }


def enrich_capital_flow(
    q: CapitalQueries, ticker: str, data: Mapping[str, object]
) -> dict[str, object]:
    """Only fill missing observations with evidence visible at the cutoff."""
    result = dict(data)
    source = cast(Mapping[str, object] | None, result.get("_field_provenance"))
    facts = _Facts(result)
    if source:
        facts.provenance.update(source)
    end = q.target.strftime("%Y%m%d")
    recent_start = (q.target - timedelta(days=60)).strftime("%Y%m%d")
    ranked = _collect_ranked_days(q, ticker, facts, recent_start, end)
    coverage = {
        "northbound": _collect_northbound(q, ticker, facts, end, ranked),
        "top10_float_holders": _collect_holders(q, ticker, facts, end),
        "block_trades_recent": _collect_blocks(q, ticker, facts, recent_start, end),
        "unlock_schedule": _collect_unlocks(q, ticker, facts, end),
        "institutional_history": _collect_funds(q, ticker, facts, end),
    }
    q.institutional_coverage = coverage["institutional_history"]
    if result:
        result["capital_flow_coverage"] = coverage
        if facts.provenance:
            result["_field_provenance"] = facts.provenance
    return result
