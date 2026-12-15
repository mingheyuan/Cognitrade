"""AKShare bank income, cash flow, leverage and comparable-company fields."""

from __future__ import annotations

from collections.abc import Mapping
from typing import TYPE_CHECKING, TypedDict

from research_system.adapters.akshare.mapping import (
    coerce_numeric,
    first_numeric,
    normalize_row,
)

if TYPE_CHECKING:
    from pandas import DataFrame


class FinancialMetric(TypedDict):
    value: object
    single: object
    yoy: object
    mom: object
    single_yoy: object
    report_date: object
    quarter_name: object


MetricTable = Mapping[str, Mapping[str, object]]
BankMeasures = dict[str, float | None]


class BankPeers(TypedDict):
    target: dict[str, object]
    industry_average: dict[str, object]
    industry_median: dict[str, object]


class PeerComparison(TypedDict):
    metrics: BankMeasures
    comparison: dict[str, BankPeers]


def parse_bank_peers(frame: DataFrame | None, symbol: str) -> BankPeers:
    peers: BankPeers = {"target": {}, "industry_average": {}, "industry_median": {}}
    # Optional SDK tables can be absent or have no tabular data.
    if frame is None or getattr(frame, "empty", True):
        return peers
    target = symbol.strip()
    for _, series in frame.iterrows():
        row = normalize_row(series.to_dict())
        labels = str(row.get("代码") or "").strip(), str(row.get("简称") or "").strip()
        if target in labels and not peers["target"]:
            peers["target"] = row
        if "行业平均" in labels and not peers["industry_average"]:
            peers["industry_average"] = row.copy()
        if "行业中值" in labels and not peers["industry_median"]:
            peers["industry_median"] = row.copy()
        if all(peers.values()):
            break
    return peers


def parse_bank_number(row: Mapping[str, object] | None, key: str) -> float | None:
    return coerce_numeric(row.get(key)) if row else None


def comparison_ratio(row: Mapping[str, object] | None, key: str) -> float | None:
    value = parse_bank_number(row, key)
    return None if value is None else value / 100.0


def compare_bank_peers(growth: BankPeers, dupont: BankPeers, valuation: BankPeers) -> BankMeasures:
    g, d, v = growth["target"], dupont["target"], valuation["target"]
    measures = {
        "peer_eps_growth_rank": coerce_numeric(g.get("基本每股收益增长率-3年复合排名")),
        "peer_revenue_growth_ttm": comparison_ratio(g, "营业收入增长率-TTM"),
        "peer_net_profit_growth_ttm": comparison_ratio(g, "净利润增长率-TTM"),
        "peer_roe_rank": coerce_numeric(d.get("ROE-3年平均排名")),
        "peer_roe_3y_avg": comparison_ratio(d, "ROE-3年平均"),
        "peer_net_margin_3y_avg": comparison_ratio(d, "净利率-3年平均"),
        "peer_total_asset_turnover_3y_avg": coerce_numeric(d.get("总资产周转率-3年平均")),
        "peer_pb_rank": coerce_numeric(v.get("市净率MRQ排名")),
        "peer_pb_mrq": coerce_numeric(v.get("市净率MRQ")),
        "peer_pe_ttm": coerce_numeric(v.get("市盈率TTM")),
    }
    averages = {
        "peer_revenue_growth_ttm": comparison_ratio(growth["industry_average"], "营业收入增长率-TTM"),
        "peer_net_profit_growth_ttm": comparison_ratio(growth["industry_average"], "净利润增长率-TTM"),
        "peer_roe_3y_avg": comparison_ratio(dupont["industry_average"], "ROE-3年平均"),
        "peer_pb_mrq": coerce_numeric(valuation["industry_average"].get("市净率MRQ")),
    }
    for name, average in averages.items():
        value = measures[name]
        if value is not None and average is not None:
            measures[f"{name}_vs_industry_avg"] = value - average
    return measures


def _metric_growth(table: MetricTable, key: str) -> object:
    item = table.get(key)
    if item is None:
        return None
    value = item.get("yoy")
    return value if value not in (None, "", False) else item.get("single_yoy")


def _metric_value(table: MetricTable, name: str) -> object:
    item = table.get(name)
    return item.get("value") if item is not None else None


def _metric_amount(table: MetricTable, *names: str) -> float | None:
    return first_numeric(*(_metric_value(table, name) for name in names))


def select_bank_measures(
    abstract: Mapping[str, object],
    analysis: Mapping[str, object],
    summary: MetricTable,
    benefit: MetricTable,
    debt: MetricTable,
    cash: MetricTable,
) -> BankMeasures:
    margin = first_numeric(
        _metric_value(summary, "sale_net_interest_ratio"),
        abstract.get("销售净利率"),
        analysis.get("销售净利率(%)"),
    )
    return {
        "roe": first_numeric(
            abstract.get("净资产收益率"),
            abstract.get("净资产收益率-摊薄"),
            analysis.get("净资产收益率(%)"),
            analysis.get("加权净资产收益率(%)"),
            _metric_value(summary, "index_weighted_avg_roe"),
            _metric_value(summary, "index_full_diluted_roe"),
        ),
        "asset_liability_ratio": first_numeric(
            abstract.get("资产负债率"), analysis.get("资产负债率(%)")
        ),
        "dividend_payout_ratio": coerce_numeric(analysis.get("股息发放率(%)")),
        "revenue_yoy": first_numeric(
            abstract.get("营业总收入同比增长率"),
            analysis.get("主营业务收入增长率(%)"),
            _metric_growth(summary, "calculate_operating_income_total_yoy_growth_ratio"),
        ),
        "net_profit_yoy": first_numeric(
            abstract.get("净利润同比增长率"),
            analysis.get("净利润增长率(%)"),
            _metric_growth(summary, "calculate_parent_holder_net_profit_yoy_growth_ratio"),
        ),
        "sales_net_interest_ratio": margin,
        "interest_margin_proxy": margin,
        "interest_income": _metric_amount(benefit, "interest_income", "financial_interest_income"),
        "interest_expenses": _metric_amount(benefit, "interest_expenses", "financial_interest_expenses"),
        "credit_impairment_loss": _metric_amount(
            benefit, "benefit_credit_impairment_loss", "assets_impairment_loss"
        ),
        "general_risk_preparation": _metric_amount(debt, "general_risk_preparation"),
        "capital_reserve": _metric_amount(debt, "capital_reserve"),
        "settle_provision": _metric_amount(debt, "settle_provision"),
        "deposits_and_deposits": _metric_amount(debt, "deposits_and_deposits"),
        "customer_loan_advance_net_addition": _metric_amount(cash, "customer_loan_advance_net_addition"),
        "customer_and_interbank_deposits_addition": _metric_amount(
            cash, "customer_and_interbank_deposits_addition", "deposits_and_funds_net_addition"
        ),
        "receive_interest_fee_and_commission_cash": _metric_amount(
            cash, "receive_interest_fee_and_commission_cash"
        ),
        "pay_interest_fee_and_commission_cash": _metric_amount(
            cash, "pay_interest_fee_and_commission_cash"
        ),
        "pay_dividends_profits_interest_cash": _metric_amount(
            cash, "pay_dividends_profits_interest_cash"
        ),
    }


def derive_bank_proxies(
    metrics: BankMeasures, abstract: Mapping[str, object], analysis: Mapping[str, object]
) -> None:
    income = metrics["interest_income"]
    expenses = metrics["interest_expenses"]
    deposits = metrics["deposits_and_deposits"]
    loans = metrics["customer_loan_advance_net_addition"]
    additions = metrics["customer_and_interbank_deposits_addition"]
    receipts = metrics["receive_interest_fee_and_commission_cash"]
    spread_base = deposits or income
    loan_base = deposits or additions
    growth_base = deposits or receipts
    metrics["net_interest_spread_proxy"] = (
        (income - expenses) / spread_base
        if income is not None and expenses is not None and spread_base
        else None
    )
    metrics["loan_to_deposit_proxy"] = loans / loan_base if loans is not None and loan_base else None
    metrics["deposit_growth_proxy"] = (
        additions / growth_base if additions is not None and growth_base else None
    )
    reserve, loss = metrics["general_risk_preparation"], metrics["credit_impairment_loss"]
    metrics["provision_coverage_proxy"] = reserve / abs(loss) if reserve and loss else None
    dividend = metrics["pay_dividends_profits_interest_cash"]
    if metrics["dividend_payout_ratio"] is None and dividend:
        profit = first_numeric(abstract.get("净利润"), analysis.get("扣除非经常性损益后的净利润(元)"))
        if profit:
            metrics["dividend_payout_ratio"] = dividend / profit
