"""Reported cash-flow periods and native valuation projections for TuShare."""

from __future__ import annotations

import ast
from copy import deepcopy
from dataclasses import dataclass
from datetime import date
from functools import lru_cache
from pathlib import Path
from typing import Protocol, TypedDict, cast

from research_system.adapters.tushare.numeric import (
    MarketQueries,
    Row,
    has_observation,
    put_observation,
    read_optional_rows,
    select_financial_rows,
)
from research_system.adapters.tushare.queries import Rows
from research_system.common.numbers import to_float, to_positive_float
from research_system.common.timeutil import parse_calendar_iso, parse_calendar_key


class _CashFlow(TypedDict):
    end_date: str
    published_at: str
    ocf: float
    capex: float
    fcf: float


class _TrailingFlow(TypedDict):
    fcf_ttm: float
    ocf_ttm: float
    capex_ttm: float
    formula: str
    financial_period: str | None
    published_at: str | None
    periods_used: list[str | None]


class _DCFResult(TypedDict):
    intrinsic_value_total: float
    assumptions: Row


class _Discount(Protocol):
    def __call__(self, *, fcf_latest: float) -> _DCFResult: ...


class _Sensitivity(Protocol):
    def __call__(
        self, fcf: float, rates: list[int], growth: list[int], price: float, /, *, shares_out: float
    ) -> Row: ...


@dataclass(frozen=True)
class _ValuationInput:
    amount: float
    api: str
    fields: list[str]
    method: str
    basis: Row


@lru_cache(maxsize=1)
def _dcf_functions() -> tuple[_Discount, _Sensitivity]:
    source = (
        Path(__file__).resolve().parents[3]
        / "domain_packs/finance_ashare/vendor/uzi_3_9_2/scripts/fetch_valuation.py"
    )
    tree = ast.parse(source.read_text(encoding="utf-8"), filename=str(source))
    names = {"simple_dcf", "dcf_sensitivity_matrix"}
    selected = [n for n in tree.body if isinstance(n, ast.FunctionDef) and n.name in names]
    if {n.name for n in selected} != names:
        raise ValueError("native_dcf_functions_changed")
    namespace: dict[str, object] = {}
    exec(compile(ast.Module(body=list(selected), type_ignores=[]), str(source), "exec"), namespace)
    return cast(_Discount, namespace["simple_dcf"]), cast(_Sensitivity, namespace["dcf_sensitivity_matrix"])


def _reported_flows(cashflow_rows: Rows, target: date) -> dict[str, _CashFlow]:
    """Compute strict-PIT TTM free cash flow (OCF - CapEx) from cashflow rows."""
    visible = select_financial_rows(cashflow_rows, target)
    by_period: dict[str, _CashFlow] = {}
    for row in visible:
        period = parse_calendar_key(row.get("end_date"))
        ocf = to_float(row.get("n_cashflow_act"))
        capex = to_float(row.get("c_pay_acq_const_fiolta"))
        if ocf is None or capex is None:
            continue
        # Keep the latest announced row per reporting period.
        if period not in by_period:
            by_period[period] = {
                "end_date": period,
                "published_at": max(
                    parse_calendar_key(row.get("ann_date")), parse_calendar_key(row.get("f_ann_date"))
                ),
                "ocf": ocf,
                "capex": abs(capex),
                "fcf": ocf - abs(capex),
            }
    return by_period


def _annual_flow(row: _CashFlow, formula: str) -> _TrailingFlow:
    return {
        "fcf_ttm": row["fcf"],
        "ocf_ttm": row["ocf"],
        "capex_ttm": row["capex"],
        "formula": formula,
        "financial_period": parse_calendar_iso(row["end_date"]),
        "published_at": parse_calendar_iso(row["published_at"]),
        "periods_used": [parse_calendar_iso(row["end_date"])],
    }


def _compute_ttm_fcf(cashflow_rows: Rows, target: date) -> _TrailingFlow | None:
    by_period = _reported_flows(cashflow_rows, target)
    if not by_period:
        return None
    latest_period = max(by_period)
    latest = by_period[latest_period]
    if latest_period.endswith("1231"):
        return _annual_flow(latest, "annual_ocf_minus_capex")
    prev_year = str(int(latest_period[:4]) - 1)
    prev_annual = by_period.get(f"{prev_year}1231")
    prev_same = by_period.get(f"{prev_year}{latest_period[4:]}")
    if prev_annual and prev_same:
        ocf_ttm = latest["ocf"] + prev_annual["ocf"] - prev_same["ocf"]
        capex_ttm = latest["capex"] + prev_annual["capex"] - prev_same["capex"]
        fcf_ttm = ocf_ttm - capex_ttm
        return {
            "fcf_ttm": fcf_ttm,
            "ocf_ttm": ocf_ttm,
            "capex_ttm": capex_ttm,
            "formula": "ttm_ytd_plus_prev_annual_minus_prev_ytd",
            "financial_period": parse_calendar_iso(latest_period),
            "published_at": parse_calendar_iso(latest["published_at"]),
            "periods_used": [
                parse_calendar_iso(latest_period),
                parse_calendar_iso(prev_annual["end_date"]),
                parse_calendar_iso(prev_same["end_date"]),
            ],
        }
    if prev_annual:
        return _annual_flow(prev_annual, "latest_annual_ocf_minus_capex")
    return None


def _valuation_input(q: MarketQueries, code: str) -> _ValuationInput | None:
    # Prefer true reported Free Cash Flow (TTM OCF - CapEx) from cashflow.
    cf_rows = read_optional_rows(
        q,
        "cashflow",
        ts_code=code,
        start_date=f"{q.target.year - 3}0101",
        end_date=q.target.strftime("%Y%m%d"),
        fields="ts_code,ann_date,f_ann_date,end_date,report_type,n_cashflow_act,c_pay_acq_const_fiolta",
    )
    ttm_fcf = _compute_ttm_fcf(cf_rows, q.target)

    if ttm_fcf and ttm_fcf["fcf_ttm"] > 0:
        fcf_input = ttm_fcf["fcf_ttm"]
        dcf_api = "cashflow"
        dcf_inputs = ["n_cashflow_act", "c_pay_acq_const_fiolta", "end_date", "ann_date", "f_ann_date"]
        dcf_method = "two_stage_dcf_on_reported_ttm_fcf"
        basis: Row = {
            "model": "reported_fcf_ttm_two_stage_dcf",
            "cash_flow_input": "reported TTM free cash flow (n_cashflow_act - c_pay_acq_const_fiolta)",
            "formula": ttm_fcf["formula"],
            "fcf_ttm_yuan": round(ttm_fcf["fcf_ttm"], 2),
            "ocf_ttm_yuan": round(ttm_fcf["ocf_ttm"], 2),
            "capex_ttm_yuan": round(ttm_fcf["capex_ttm"], 2),
            "financial_period": ttm_fcf["financial_period"],
            "periods_used": ttm_fcf["periods_used"],
            "published_at": ttm_fcf["published_at"],
        }
    else:
        income = select_financial_rows(
            read_optional_rows(
                q,
                "income",
                ts_code=code,
                start_date=f"{q.target.year - 7}0101",
                end_date=q.target.strftime("%Y%m%d"),
                fields="ts_code,ann_date,f_ann_date,end_date,report_type,n_income_attr_p",
            ),
            q.target,
        )
        annual = next((r for r in income if parse_calendar_key(r.get("end_date")).endswith("1231")), None)
        if annual is None:
            return None
        profit = to_positive_float(annual.get("n_income_attr_p"))
        if profit is None:
            return None
        fcf_input = profit * 0.8
        dcf_api = "income"
        dcf_inputs = ["n_income_attr_p", "end_date", "ann_date", "f_ann_date"]
        dcf_method = "native_simple_dcf_net_profit_times_0.8_proxy"
        basis = {
            "model": "native UZI simple_dcf",
            "cash_flow_input": "annual parent net profit × 0.8 proxy; not reported FCF",
            "financial_period": parse_calendar_iso(annual.get("end_date")),
            "published_at": parse_calendar_iso(
                max(parse_calendar_key(annual.get("ann_date")), parse_calendar_key(annual.get("f_ann_date")))
            ),
            "fallback_reason": ("reported_ttm_fcf_non_positive" if ttm_fcf else "cashflow_unavailable"),
            **({"reported_ttm_fcf_yuan": round(ttm_fcf["fcf_ttm"], 2)} if ttm_fcf else {}),
        }

    return _ValuationInput(fcf_input, dcf_api, dcf_inputs, dcf_method, basis)


def enrich_valuation(q: MarketQueries, code: str, data: Row) -> Row:
    result = deepcopy(data)
    cached = result.pop("_tushare_daily_basic", None)
    if has_observation(result.get("dcf")):
        return result
    simple_dcf, sensitivity = _dcf_functions()
    model = _valuation_input(q, code)
    if model is None:
        return result
    dcf = simple_dcf(fcf_latest=model.amount)
    model.basis["assumptions"] = dcf["assumptions"]
    put_observation(result, "dcf_simple", dcf, api=model.api, inputs=model.fields, method=model.method)
    put_observation(
        result,
        "dcf",
        f"¥{dcf['intrinsic_value_total'] / 1e8:.1f}亿",
        api=model.api,
        inputs=model.fields[:2],
        method="reported_fcf_dcf_display" if model.api == "cashflow" else "native_dcf_display",
    )
    put_observation(
        result, "dcf_basis", model.basis, api=model.api, inputs=model.fields, method="dcf_model_provenance"
    )
    _add_sensitivity(result, cached, q.target, model, sensitivity)
    return result


def _add_sensitivity(
    result: Row, cached: object, target: date, model: _ValuationInput, sensitivity: _Sensitivity
) -> None:
    shares = to_float(result.get("shares_outstanding"))
    price = to_float(result.get("price"))
    # Router's valuation history contains PE/PB, not a stock price. Never use
    # PE as price or assume native's historical 1e9-share convenience default.
    if (
        isinstance(cached, dict)
        and (day := parse_calendar_key(cached.get("trade_date")))
        and day <= target.strftime("%Y%m%d")
    ):
        price = price if price is not None else to_float(cached.get("close"))
        raw_shares = to_float(cached.get("total_share"))
        shares = shares if shares is not None else raw_shares * 10000 if raw_shares is not None else None
    if shares is not None and shares > 0 and price is not None and price > 0:
        matrix = sensitivity(model.amount, [8, 9, 10, 11, 12], [6, 8, 10, 12], price, shares_out=shares)
        put_observation(
            result,
            "dcf_sensitivity",
            matrix,
            api=f"{model.api}+daily_basic",
            inputs=[f"{model.api}.{model.fields[0]}", "daily_basic.total_share", "daily_basic.close"],
            method="reported_fcf_dcf_sensitivity_matrix"
            if model.api == "cashflow"
            else "native_dcf_sensitivity_matrix",
        )
