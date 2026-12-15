"""TuShare capital flow snapshot with a separate fund disclosure budget."""

from __future__ import annotations

from collections.abc import Callable
from datetime import date, datetime, timedelta
from typing import TYPE_CHECKING, TypedDict, cast
from zoneinfo import ZoneInfo

from research_system.adapters.tushare.client import create_tushare_client
from research_system.adapters.tushare.mapping import tushare_code
from research_system.adapters.tushare.observations import (
    compact_date,
    has_data,
    select_visible_rows,
)
from research_system.common.numbers import scaled_float, to_float
from research_system.common.timeutil import parse_date_prefix_iso

if TYPE_CHECKING:
    from research_system.adapters.tushare.session import DimensionQueries


class TuShareCapitalFlowAdapter:
    vendor_name = "tushare"

    def __init__(
        self,
        token: str,
        *,
        endpoint: str | None = None,
        timeout: float = 15.0,
        source_id: str = "tushare",
    ) -> None:
        self.token = str(token or "").strip()
        self.endpoint = endpoint
        self.timeout = timeout
        self.source_id = source_id

    def get_capital_flow_snapshot(
        self,
        *,
        symbol: str,
        as_of_date: date | None = None,
        cutoff_at: datetime | None = None,
        query_budget_seconds: float | None = None,
        institutional_budget_seconds: float | None = None,
    ) -> dict[str, object]:
        pro = create_tushare_client(
            self.token,
            endpoint=self.endpoint,
            timeout=self.timeout,
            source_id=self.source_id,
        )
        target = as_of_date or datetime.now(ZoneInfo("Asia/Shanghai")).date()
        from research_system.adapters.tushare.session import DimensionQueries

        queries = DimensionQueries(pro, target)
        if query_budget_seconds is not None:
            from time import monotonic

            queries.deadline = min(queries.deadline, monotonic() + query_budget_seconds)
        queries.cutoff_at = cutoff_at
        from research_system.adapters.vendors.institutional_query_budget import (
            INSTITUTIONAL_BUDGETS,
        )

        queries.institutional_budget_seconds = (
            institutional_budget_seconds
            if institutional_budget_seconds is not None
            else INSTITUTIONAL_BUDGETS.get(self.source_id, 45.0)
        )
        data = collect_capital_flow(queries, tushare_code(symbol))
        if not data:
            return {
                "availability": "no_data",
                "capital_flow_coverage": {
                    "institutional_history": queries.institutional_coverage
                },
            }
        return {
            "symbol": symbol,
            **data,
            "main_flow_rank": None,
            "main_flow_rank_status": "not_provided_by_tushare_moneyflow",
        }


class _Flow(TypedDict):
    日期: str
    date: str
    主力净流入: float
    main_net_inflow: float
    amount_unit: str
    source_metric: str


def _net_amount(row: dict[str, object], source: str) -> float | None:
    if source.startswith("moneyflow_dc"):
        return scaled_float(row.get("net_amount"), 10000)
    large_buy, extra_buy, large_sell, extra_sell = (
        to_float(row.get(field))
        for field in (
            "buy_lg_amount",
            "buy_elg_amount",
            "sell_lg_amount",
            "sell_elg_amount",
        )
    )
    if (
        large_buy is None
        or extra_buy is None
        or large_sell is None
        or extra_sell is None
    ):
        return None
    return (large_buy + extra_buy - large_sell - extra_sell) * 10000


def _collect_main_flows(q: DimensionQueries, ticker: str, start: str) -> list[_Flow]:
    end = q.target.strftime("%Y%m%d")
    rows = q.rows(
        "moneyflow_dc", ts_code=ticker, start_date=start, end_date=end, optional=True
    )
    flow_source = "moneyflow_dc.net_amount"
    if not rows:
        rows = q.rows(
            "moneyflow", ts_code=ticker, start_date=start, end_date=end, optional=True
        )
        flow_source = "moneyflow.large_and_extra_large_net_amount"
    flows: list[_Flow] = []
    for row in select_visible_rows(rows, q.target, "trade_date"):
        if compact_date(row.get("trade_date")) < start:
            continue
        main_amount = _net_amount(row, flow_source)
        if main_amount is not None:
            day = parse_date_prefix_iso(row["trade_date"])
            flows.append(
                {
                    "日期": day,
                    "date": day,
                    "主力净流入": main_amount,
                    "main_net_inflow": main_amount,
                    "amount_unit": "CNY",
                    "source_metric": flow_source,
                }
            )
    return sorted(
        {row["date"]: row for row in flows}.values(), key=lambda row: row["date"]
    )[-20:]


def collect_capital_flow(q: DimensionQueries, ticker: str) -> dict[str, object]:
    from research_system.adapters.tushare.margin import collect_margin

    data = collect_margin(q, ticker)
    start = (q.target - timedelta(days=60)).strftime("%Y%m%d")
    flows = _collect_main_flows(q, ticker, start)
    if flows:
        data.update(
            money_flow=flows,
            main_fund_flow_20d=flows,
            recent_flows=flows,
            latest_flow=flows[-1],
            main_20d=f"{sum(row['主力净流入'] for row in flows) / 1e8:+.2f}亿",
        )
    from research_system.adapters.vendors.holder_count_history import (
        collect_holder_history,
    )

    read_holders: Callable[[DimensionQueries, str], dict[str, object]] = (
        collect_holder_history
    )
    holder_data = read_holders(q, ticker)
    provenance = {
        **cast(dict[str, object], data.get("_field_provenance", {})),
        **cast(dict[str, object], holder_data.pop("_field_provenance", {})),
    }
    data.update(holder_data)
    data["_field_provenance"] = provenance
    data["query_window"] = {
        "start": parse_date_prefix_iso(start),
        "end": q.target.isoformat(),
    }
    from research_system.adapters.tushare.capital_enrichment import enrich_capital_flow

    enriched = enrich_capital_flow(q, ticker, data)
    diagnostics = {
        "margin_coverage",
        "holder_count_coverage",
        "capital_flow_coverage",
        "query_window",
        "_field_provenance",
    }
    # Failure diagnostics alone must not select an endpoint as an available source.
    from research_system.adapters.vendors.main_fund_flow import normalize_main_fund_flow

    normalize: Callable[..., dict[str, object]] = normalize_main_fund_flow
    return (
        normalize(enriched, as_of_date=q.target)
        if any(
            has_data(value) for key, value in enriched.items() if key not in diagnostics
        )
        else {}
    )
