"""TuShare statements and annual history bounded by publication date."""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from datetime import date
from time import monotonic
from typing import TYPE_CHECKING, cast

from research_system.adapters.akshare.mapping import coerce_numeric
from research_system.adapters.tushare.client import create_tushare_client
from research_system.adapters.tushare.mapping import frame_records, tushare_code
from research_system.adapters.tushare.queries import (
    QUERY_ERRORS,
    Rows,
    record_query_failure,
)
from research_system.adapters.vendors.tushare_numeric_enrichment import (
    financial_extra_projection,
    visible_dividends,
)
from research_system.common.timeutil import parse_numeric_date_key

if TYPE_CHECKING:
    from pandas import DataFrame


def _latest_row(rows: Rows) -> dict[str, object]:
    # The public snapshot represents a missing statement as an empty object.
    return rows[0] if rows else {}


class TuShareFundamentalAdapter:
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
        if not self.token:
            raise ValueError("tushare token is required")

    def get_fundamental_snapshot(
        self, *, symbol: str, as_of_date: date | None = None
    ) -> dict[str, object]:
        enrichment_deadline = monotonic() + 22
        pro = create_tushare_client(
            self.token,
            endpoint=self.endpoint,
            timeout=self.timeout,
            source_id=self.source_id,
        )
        target = as_of_date or date.today()
        ts_code = tushare_code(symbol)
        bounds = {
            "ts_code": ts_code,
            "start_date": f"{target.year - 7}0101",
            "end_date": target.strftime("%Y%m%d"),
            "limit": 500,
        }
        calls = {
            "basic": lambda: pro.stock_basic(
                ts_code=ts_code,
                fields="ts_code,symbol,name,area,industry,market,list_date",
            ),
            "indicator": lambda: pro.fina_indicator(**bounds),
            "daily_basic": lambda: pro.daily_basic(
                ts_code=ts_code, end_date=target.strftime("%Y%m%d"), limit=20
            ),
            "income": lambda: pro.income(**bounds),
            "balance": lambda: pro.balancesheet(**bounds),
            "cash_flow": lambda: pro.cashflow(**bounds),
        }
        rows: dict[str, Rows] = {}
        unavailable: list[str] = []
        # One bounded request per interface, with three independent requests at
        # most. A slow optional table cannot spend six serial timeout budgets.
        with ThreadPoolExecutor(max_workers=3) as pool:
            pending = {name: pool.submit(call) for name, call in calls.items()}
            for name, future in pending.items():
                try:
                    raw = frame_records(future.result())
                    if name == "basic":
                        rows[name] = self.basic_rows(raw, as_of_date)
                    else:
                        rows[name] = self.visible_rows(
                            raw, target, daily=name == "daily_basic"
                        )
                except QUERY_ERRORS as exc:
                    record_query_failure(exc)
                    rows[name] = []
                    unavailable.append(name)
        self._require_financial_values(rows)
        # Optional enrichment uses only the time remaining in this source's
        # budget. It must not add a third full timeout batch to the six core
        # financial requests or discard statements already acquired.
        from research_system.adapters.vendors.tushare_dimension_router import (
            DimensionQueries,
        )

        q = DimensionQueries(pro, target)
        q.deadline = min(q.deadline, enrichment_deadline)
        rows["dividends"] = visible_dividends(
            q.rows(
                "dividend",
                optional=True,
                ts_code=ts_code,
                fields="ts_code,end_date,ann_date,div_proc,cash_div_tax,imp_ann_date,ex_date",
                limit=1000,
            ),
            target,
        )
        if q.errors:
            unavailable.append("dividends")
        native, history = self._financial_projection(rows)
        financial_extra_projection(rows, native)
        return self._snapshot_payload(symbol, rows, history, native, unavailable)

    @staticmethod
    def _require_financial_values(rows: dict[str, Rows]) -> None:
        financial_keys = {
            "indicator": (
                "roe_waa",
                "netprofit_margin",
                "grossprofit_margin",
                "or_yoy",
                "current_ratio",
                "debt_to_assets",
                "npta",
            ),
            "income": ("revenue", "total_revenue", "n_income_attr_p"),
            "balance": ("money_cap", "total_liab", "total_hldr_eqy_exc_min_int"),
            "cash_flow": ("n_cashflow_act",),
        }
        if not any(
            coerce_numeric(row.get(key)) is not None
            for name, keys in financial_keys.items()
            for row in rows[name]
            for key in keys
        ):
            raise ValueError("no fundamental data returned from financial interfaces")

    @staticmethod
    def _snapshot_payload(
        symbol: str,
        rows: dict[str, Rows],
        history: Rows,
        native: dict[str, object],
        unavailable: list[str],
    ) -> dict[str, object]:
        return {
            "symbol": symbol,
            "info": _latest_row(rows["basic"]),
            "financial_abstract": {
                name: _latest_row(rows[key])
                for name, key in (
                    ("income", "income"),
                    ("balance", "balance"),
                    ("cash_flow", "cash_flow"),
                )
            },
            "financial_abstract_history": history,
            "financial_analysis": _latest_row(rows["indicator"]),
            "financial_health": native["financial_health"],
            "financial_data": native,
            "financial_units": {
                "statements": "CNY",
                "native_monetary_history": "CNY_100million",
                "ratios": "percent_except_current_ratio_and_ocf_ratio",
            },
            "market_valuation": _latest_row(rows["daily_basic"]),
            "financial_statements": {
                name: rows[name] for name in ("income", "balance", "cash_flow")
            },
            "financial_indicator_history": rows["indicator"],
            "dividend_disclosures": rows["dividends"],
            "unavailable_interfaces": unavailable,
        }

    @classmethod
    def basic_rows(cls, rows: Rows, as_of_date: date | None) -> Rows:
        if as_of_date is None:
            return rows
        cutoff = as_of_date.strftime("%Y%m%d")
        # Company full name and controller follow UZI's current-profile
        # semantics even in historical reports. Other identity fields still
        # require dated records; listing eligibility remains cutoff-bounded.
        fields = ("ts_code", "symbol", "list_date", "fullname", "act_name")
        return [
            {key: row[key] for key in fields if key in row}
            for row in rows
            if (listed := parse_numeric_date_key(row.get("list_date")))
            and listed <= cutoff
        ]

    @classmethod
    def visible_rows(cls, rows: Rows, target: date, *, daily: bool = False) -> Rows:
        cutoff = target.strftime("%Y%m%d")
        dated: list[tuple[tuple[str, str, str], dict[str, object]]] = []
        for row in rows:
            period = parse_numeric_date_key(row.get("trade_date" if daily else "end_date"))
            if not period or period > cutoff:
                continue
            published = max(
                parse_numeric_date_key(row.get("ann_date")),
                parse_numeric_date_key(row.get("f_ann_date")),
            )
            if not daily:
                # Parent-only and superseded statements are not comparable to consolidated reports.
                report_type = str(row.get("report_type") or "").removesuffix(".0")
                if not published or published > cutoff or report_type not in ("", "1", "4"):
                    continue
            dated.append(((period, published, str(row.get("update_flag") or "")), row))
        dated.sort(key=lambda item: item[0], reverse=True)
        unique: dict[str, dict[str, object]] = {}
        for (period, _, _), row in dated:
            unique.setdefault(period, row)
        return list(unique.values())

    _visible_rows = visible_rows
    _basic_rows = basic_rows

    @classmethod
    def _financial_projection(
        cls, rows: dict[str, Rows]
    ) -> tuple[dict[str, object], Rows]:
        by_period = {
            name: {
                parse_numeric_date_key(row.get("end_date")): row for row in rows[name]
            }
            for name in ("income", "balance", "cash_flow", "indicator")
        }
        annual_periods = sorted(
            {
                period
                for items in by_period.values()
                for period in items
                if period.endswith("1231")
            }
        )[-6:]
        history, periods = cls._annual_history(by_period, annual_periods)
        latest = _latest_row(rows["indicator"])
        annual = next(
            (
                row
                for row in rows["indicator"]
                if parse_numeric_date_key(row.get("end_date")).endswith("1231")
            ),
            {},
        )
        health = cls._financial_health(latest, annual, _latest_row(rows["balance"]))
        basis = {
            "roic": "native UZI alias: total-assets net profit ratio (Tushare npta), not ROIC",
            "cash_total_debt_equity_unit": "CNY_100million",
        }
        native: dict[str, object] = {
            "periods": periods,
            "financial_health": health,
            "financial_years": [period[:4] for period in annual_periods],
            "financial_health_basis": basis,
        }
        for dest, source, row in (
            ("roe", "roe_waa", annual),
            ("roe_mrq", "roe_waa", latest),
            ("net_margin", "netprofit_margin", annual),
            ("gross_margin", "grossprofit_margin", latest),
            ("revenue_growth", "or_yoy", latest),
        ):
            value = coerce_numeric(row.get(source))
            if value is not None:
                native[dest] = f"{value:.1f}%"
        for dest, source in (
            ("revenue_history", "revenue"),
            ("net_profit_history", "net_profit"),
        ):
            # Keep gaps explicit rather than shifting years or inventing zero.
            native[dest] = [
                cast(float, coerce_numeric(str(row[source]).removesuffix("元"))) / 1e8
                if row[source] is not None
                else None
                for row in history
            ]
        native["roe_history"] = [row["roe"] for row in history]
        native["financial_period"] = (
            parse_numeric_date_key(annual.get("end_date")) or None
        )
        native["revenue_growth_period"] = (
            parse_numeric_date_key(latest.get("end_date")) or None
        )
        growth = coerce_numeric(latest.get("or_yoy"))
        if growth is not None:
            native.update(
                revenue_growth_yoy=growth,
                revenue_growth_basis="reported_yoy",
                revenue_growth_source="fina_indicator.or_yoy",
            )
        cls._add_cash_flow(
            rows["cash_flow"], by_period["income"], native, health, basis
        )
        return native, history

    @staticmethod
    def _annual_history(
        by_period: dict[str, dict[str, dict[str, object]]], annual_periods: list[str]
    ) -> tuple[Rows, Rows]:
        history: Rows = []
        periods: Rows = []
        for period in annual_periods:
            income = by_period["income"].get(period, {})
            cash = by_period["cash_flow"].get(period, {})
            indicator = by_period["indicator"].get(period, {})
            revenue = coerce_numeric(income.get("total_revenue"))
            if revenue is None:
                revenue = coerce_numeric(income.get("revenue"))
            profit = coerce_numeric(income.get("n_income_attr_p"))
            ocf = coerce_numeric(cash.get("n_cashflow_act"))
            weighted_roe = coerce_numeric(indicator.get("roe_waa"))
            history.append(
                {
                    "period": period,
                    "revenue": f"{revenue}元" if revenue is not None else None,
                    "net_profit": f"{profit}元" if profit is not None else None,
                    "roe": weighted_roe,
                }
            )
            annual: dict[str, object] = {
                "period": period,
                "revenue": revenue,
                "net_profit": profit,
                "operating_cash_flow": ocf,
                "roe": weighted_roe,
                "currency": "CNY",
            }
            if any(
                annual[key] is not None
                for key in ("revenue", "net_profit", "operating_cash_flow")
            ):
                periods.append(annual)
        return history, periods

    @staticmethod
    def _financial_health(
        latest: dict[str, object], annual: dict[str, object], balance: dict[str, object]
    ) -> dict[str, float]:
        health: dict[str, float] = {}
        for source, dest, row in (
            ("current_ratio", "current_ratio", latest),
            ("debt_to_assets", "debt_ratio", latest),
            ("npta", "roic", annual),
            ("netprofit_margin", "net_margin_pct", annual),
        ):
            value = coerce_numeric(row.get(source))
            if value is not None:
                health[dest] = value
        for source, dest in (
            ("money_cap", "cash"),
            ("total_liab", "total_debt"),
            ("total_hldr_eqy_exc_min_int", "equity"),
        ):
            value = coerce_numeric(balance.get(source))
            if value is not None:
                health[dest] = round(value / 1e8, 4)
        return health

    @staticmethod
    def _add_cash_flow(
        rows: Rows,
        income: dict[str, dict[str, object]],
        native: dict[str, object],
        health: dict[str, float],
        basis: dict[str, str],
    ) -> None:
        observations = [
            (row, amount)
            for row in rows
            if (amount := coerce_numeric(row.get("n_cashflow_act"))) is not None
        ]
        if not observations:
            return
        latest_cash, cash_value = observations[0]
        cash_period = parse_numeric_date_key(latest_cash.get("end_date"))
        native.update(
            ocf=f"{cash_value / 1e8:.1f}亿",
            operating_cash_flow=f"{cash_value / 1e8:.1f}亿",
            operating_cash_flow_yi=cash_value / 1e8,
            ocf_period=cash_period,
            ocf_history=[value / 1e8 for _, value in observations[:6]],
        )
        profit = coerce_numeric(income.get(cash_period, {}).get("n_income_attr_p"))
        if profit not in (None, 0):
            ratio = round(cash_value / profit, 4)
            native["ocf_to_net_income_ratio"] = ratio
            native["ocf_to_net_income_period"] = cash_period
            health["ocf_to_net_income_ratio"] = ratio
            health["fcf_margin"] = round(ratio * 100, 2)
            basis["fcf_margin"] = (
                "native UZI alias: OCF / same-period parent net profit percent, not FCF margin"
            )

    @classmethod
    def _filter_frame_as_of(
        cls, frame: DataFrame | None, as_of_date: date | None
    ) -> DataFrame | None:
        # Compatibility for callers outside this adapter; historical statements
        # require publication dates rather than merely a past reporting period.
        if frame is None or getattr(frame, "empty", True) or as_of_date is None:
            return frame
        rows = cls.visible_rows(
            frame_records(frame), as_of_date, daily="trade_date" in frame.columns
        )
        return frame.__class__(rows, columns=frame.columns)
