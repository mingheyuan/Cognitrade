"""TuShare capital flow snapshot with a separate fund disclosure budget."""

from __future__ import annotations

from datetime import date, datetime
from zoneinfo import ZoneInfo

from research_system.adapters.tushare.client import create_tushare_client
from research_system.adapters.tushare.mapping import tushare_code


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
        from research_system.adapters.vendors.tushare_dimension_router import (
            collect_capital_flow,
        )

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
