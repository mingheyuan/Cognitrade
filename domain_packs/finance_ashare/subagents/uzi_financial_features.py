"""Read reported UZI financial metrics and their time series in source order."""

from __future__ import annotations

import re
from collections.abc import Callable, Iterable, Mapping
from typing import NamedTuple, cast

from domain_packs.finance_ashare.subagents.uzi_kline_features import read_quote_metric
from research_system.common.numbers import parse_percentage_points
from research_system.common.records import parse_optional_record


class ReportedMetric(NamedTuple):
    value: float | None
    source: str | None

    def percentage(self) -> ReportedMetric:
        if self.value is not None and abs(self.value) <= 1:
            return ReportedMetric(self.value * 100, self.source)
        return self


class FinancialHistory(NamedTuple):
    revenue_growth_3y_cagr: float | None
    net_profit_growth_3y: float | None
    roe_5y_min: float | None
    roe_5y_above_15: int | None
    consecutive_profit_years: int | None
    pe_quantile_5y: float | None

    def sources(self) -> dict[str, str]:
        sources = {
            name: "financial_abstract_history"
            for name, value in {
                "revenue_growth_3y_cagr": self.revenue_growth_3y_cagr,
                "rev_growth_3y": self.revenue_growth_3y_cagr,
                "rev_growth_3y_pct": self.revenue_growth_3y_cagr,
                "net_profit_growth_3y": self.net_profit_growth_3y,
                "roe_5y_min": self.roe_5y_min,
                "roe_5y_above_15": self.roe_5y_above_15,
                "consecutive_profit_years": self.consecutive_profit_years,
            }.items()
            if value is not None
        }
        if self.pe_quantile_5y is not None:
            sources["pe_quantile_5y"] = "market_snapshot.market_overview.valuation_history"
        return sources


def parse_financial_section(facts: Mapping[str, object], *names: str) -> dict[str, object]:
    """The first dictionary takes precedence even when its contents are empty."""
    for name in names:
        value = parse_optional_record(facts.get(name))
        if value is not None:
            return value
    return {}


def parse_financial_amount(value: object) -> float | None:
    """Normalize financial amounts to the Pack's 亿元 unit when needed."""

    if isinstance(value, bool) or value is None:
        return None
    text = str(value).strip().replace(",", "").replace("¥", "").replace("人民币", "")
    if not text or text.lower() in {"-", "--", "—", "none", "nan", "n/a"}:
        return None
    match = re.search(r"[-+]?\d+(?:\.\d+)?", text)
    number = parse_percentage_points(match.group(0)) if match else None
    if number is None:
        return None
    if "万亿" in text:
        return number * 10_000
    if "亿" in text:
        return number
    if "万" in text:
        return number / 10_000
    return number / 100_000_000 if abs(number) >= 1_000_000 else number


def _parse_metric(
    fields: Mapping[str, object],
    keys: tuple[str, ...],
    convert: Callable[[object], float | None],
) -> float | None:
    for key in keys:
        raw = fields.get(key)
        if isinstance(raw, dict):
            for nested in ("value", "single", "latest", "current"):
                number = convert(raw.get(nested))
                if number is not None:
                    return number
        else:
            number = convert(raw)
            if number is not None:
                return number
    return None


class FinancialFields:
    def __init__(
        self,
        market: Mapping[str, object],
        fundamental: Mapping[str, object],
        valuation: Mapping[str, object],
    ) -> None:
        self.market = parse_financial_section(market, "market_overview", "spot")
        self.financial = parse_financial_section(fundamental, "financial_abstract", "financials")
        self.info = parse_financial_section(fundamental, "info", "company_info")
        self.banking = parse_financial_section(fundamental, "banking_metrics")
        self.fundamental = fundamental
        # Direct market observations have priority over reported and derived valuation fields.
        self.sections: tuple[tuple[str, Mapping[str, object]], ...] = (
            ("market_overview", self.market),
            ("financial_abstract", self.financial),
            (
                "financial_analysis",
                parse_financial_section(fundamental, "financial_analysis", "financial_indicator"),
            ),
            ("info", self.info),
            ("banking_metrics", self.banking),
            *(
                (key, parse_financial_section(fundamental, key))
                for key in (
                    "financial_abstract_new",
                    "financial_benefit_new",
                    "financial_debt_new",
                    "financial_cash_new",
                    "financial_health",
                )
            ),
            ("valuation", valuation),
        )

    def _find(self, keys: tuple[str, ...], convert: Callable[[object], float | None]) -> ReportedMetric:
        for name, section in self.sections:
            value = _parse_metric(section, keys, convert)
            if value is not None:
                return ReportedMetric(value, name)
        return ReportedMetric(None, None)

    def number(self, keys: tuple[str, ...]) -> ReportedMetric:
        return self._find(keys, parse_percentage_points)

    def amount(self, keys: tuple[str, ...]) -> ReportedMetric:
        return self._find(keys, parse_financial_amount)


def _parse_history_rows(raw: object) -> list[dict[str, object]]:
    return [row for row in cast(Iterable[object], raw or []) if isinstance(row, dict)]


def _report_year(row: Mapping[str, object]) -> int:
    year = str(row.get("报告期") or row.get("report_date") or "")[:4]
    return int(year) if year.isdigit() else 0


def _growth_over_three_periods(observations: list[float]) -> float | None:
    if len(observations) >= 4 and observations[-1] > 0 and observations[-4] > 0:
        growth: float = ((observations[-1] / observations[-4]) ** (1 / 3) - 1) * 100
        return growth
    return None


def _pe_percentile(market: Mapping[str, object], pe: float | None) -> float | None:
    valuation_history = _parse_history_rows(market.get("valuation_history"))
    historical_pe = [
        value
        for row in valuation_history
        if (value := read_quote_metric(row, ("PE(TTM)", "pe_ttm", "pe"))) is not None and value > 0
    ]
    return (
        sum(value <= pe for value in historical_pe) / len(historical_pe) * 100
        if pe is not None and pe > 0 and len(historical_pe) >= 250
        else None
    )


def read_financial_history(fields: FinancialFields, pe: float | None) -> FinancialHistory:
    annual_history = _parse_history_rows(fields.fundamental.get("financial_abstract_history"))
    annual_history.sort(key=_report_year)
    annual_revenues = [
        value
        for row in annual_history
        if (value := _parse_metric(row, ("营业总收入", "营业收入", "revenue"), parse_financial_amount))
        is not None
    ]
    annual_profits = [
        value
        for row in annual_history
        if (value := _parse_metric(row, ("净利润", "归母净利润", "net_profit"), parse_financial_amount))
        is not None
    ]
    annual_roes = [
        value
        for row in annual_history
        if (value := _parse_metric(row, ("净资产收益率", "ROE", "roe"), parse_percentage_points))
        is not None
    ]
    roe_5y_min = min(annual_roes[-5:]) if len(annual_roes) >= 5 else None
    roe_5y_above_15 = sum(value > 15 for value in annual_roes[-5:]) if len(annual_roes) >= 5 else None
    consecutive_profit_years: int | None = None
    if annual_profits:
        consecutive_profit_years = 0
        for value in reversed(annual_profits):
            if value <= 0:
                break
            consecutive_profit_years += 1

    return FinancialHistory(
        _growth_over_three_periods(annual_revenues),
        _growth_over_three_periods(annual_profits),
        roe_5y_min,
        roe_5y_above_15,
        consecutive_profit_years,
        _pe_percentile(fields.market, pe),
    )


def _metric_sources(*metrics: ReportedMetric) -> str:
    return "+".join(metric.source for metric in metrics if metric.source)


def _read_debt(fields: FinancialFields) -> tuple[ReportedMetric, str | None]:
    direct_debt = fields.amount(
        ("total_debt_yi", "total_debt", "interest_bearing_debt", "有息负债", "债务合计")
    )
    if direct_debt.value is not None:
        return direct_debt, None
    parts = (
        fields.amount(("short_term_debt", "short_term_borrowings", "short_term_loan", "短期借款")),
        fields.amount(("long_term_debt", "long_term_borrowings", "long_term_loan", "长期借款")),
        fields.amount(
            ("year_non_current_debt", "current_portion_long_term_debt", "一年内到期的非流动负债")
        ),
        fields.amount(("bonds_payable", "payable_short_term_bonds", "应付债券")),
        fields.amount(("lease_debt", "lease_liabilities", "租赁负债")),
    )
    amounts = [part.value for part in parts if part.value is not None]
    if not amounts:
        return direct_debt, None
    source = "+".join(dict.fromkeys(part.source for part in parts if part.source))
    return ReportedMetric(
        sum(amounts), source
    ), "short_term_debt + long_term_debt + current_portion + bonds + lease_liabilities"


def _read_roe(fields: FinancialFields) -> ReportedMetric:
    banking = read_quote_metric(fields.banking, ("roe",))
    if banking is not None:
        return ReportedMetric(banking, "banking_metrics")
    financial = read_quote_metric(fields.financial, ("roe", "ROE"))
    if financial is not None:
        return ReportedMetric(financial, "financial_abstract")
    return fields.number(
        (
            "roe",
            "ROE",
            "净资产收益率",
            "净资产收益率(%)",
            "加权净资产收益率(%)",
            "index_weighted_avg_roe",
            "index_full_diluted_roe",
        )
    )


class FinancialFeatures:
    """Compute each financial observation once, retaining its source for projection."""

    def __init__(self, fields: FinancialFields) -> None:
        market = fields.market
        self.price = read_quote_metric(market, ("latest_price", "price", "spot", "收盘", "close"))
        self.market_cap = parse_financial_amount(
            read_quote_metric(market, ("market_cap", "market_cap_yi", "总市值"))
        )
        shares = read_quote_metric(
            market, ("shares_outstanding_yi", "shares", "total_shares", "总股本")
        )
        if shares is not None and abs(shares) >= 1_000_000:
            shares /= 100_000_000
        self._read_income(fields)
        self.total_assets = fields.amount(
            (
                "total_assets_yi",
                "total_assets",
                "assets_total",
                "debt_and_equity_total",
                "资产总计",
                "资产总额",
            )
        )
        self.total_liabilities = fields.amount(
            ("total_liabilities_yi", "total_liabilities", "负债合计", "负债总额")
        )
        self.cash = fields.amount(
            ("cash_yi", "cash", "货币资金", "现金及现金等价物", "cash_and_equivalents")
        )
        self.equity = fields.amount(
            ("equity_yi", "equity", "total_parent_equity", "归属母公司股东权益", "所有者权益合计")
        )
        self.total_debt, self.debt_derivation = _read_debt(fields)
        self.ebitda = fields.amount(("ebitda_yi", "ebitda", "EBITDA", "息税折旧摊销前利润"))
        self.eps = fields.number(("eps", "EPS", "每股收益", "基本每股收益"))
        if shares is None and self.market_cap is not None and self.price is not None and self.price > 0:
            shares = self.market_cap / self.price
        self.shares = shares
        self.net_margin = self._read_net_margin(fields)
        self._read_valuation(fields)
        self._read_ratios(fields)
        self.pct_change = read_quote_metric(market, ("pct_change", "change_pct", "涨跌幅"))
        self._read_growth(fields)
        self.amount = read_quote_metric(market, ("amount", "成交额"))
        self.gross_margin = fields.number(
            ("gross_margin", "销售毛利率", "销售毛利率(%)", "主营业务利润率(%)", "sale_gross_margin")
        ).percentage()
        self.current_ratio = fields.number(("current_ratio", "流动比率"))
        self._read_cash_flow(fields)
        self.history = read_financial_history(fields, self.pe)
        segments = fields.financial.get("segments") or fields.financial.get("segment_revenue")
        self.segments = segments if isinstance(segments, list) else None

    def _read_income(self, fields: FinancialFields) -> None:
        self.revenue = fields.amount(
            (
                "revenue",
                "revenue_latest_yi",
                "营业收入",
                "营业总收入",
                "主营业务收入",
                "operating_revenue",
                "operating_income_total",
            )
        )
        self.net_profit = fields.amount(
            ("net_profit", "net_profit_latest_yi", "归母净利润", "净利润", "net_income")
        )
        self.fcf = fields.amount(
            (
                "fcf_latest_yi",
                "free_cash_flow",
                "free_cash_flow_yi",
                "自由现金流",
            )
        )
        self.operating_cash_flow = fields.amount(
            (
                "operating_cash_flow_yi",
                "operating_cash_flow",
                "ocf",
                "经营活动现金流净额",
                "经营活动产生的现金流量净额",
                "act_cash_flow_net",
            )
        )
        self.ocf_to_net_income_ratio = fields.number(
            (
                "ocf_to_net_income_ratio",
                "经营现金流净额/净利润",
                "经营现金净流量与净利润的比率(%)",
            )
        )
        self.ocf_ratio_derivation: str | None = None
        ocf = self.operating_cash_flow.value
        profit = self.net_profit.value
        if self.ocf_to_net_income_ratio.value is None and ocf is not None and profit not in (None, 0):
            sources = _metric_sources(self.operating_cash_flow, self.net_profit)
            self.ocf_to_net_income_ratio = ReportedMetric(ocf / profit, sources)
            self.ocf_ratio_derivation = "operating_cash_flow_yi / net_profit_latest_yi"

    def _read_net_margin(self, fields: FinancialFields) -> ReportedMetric:
        margin = read_quote_metric(fields.financial, ("net_margin", "净利率"))
        if margin is not None:
            return ReportedMetric(margin, "financial_abstract").percentage()
        reported = fields.number(
            ("net_margin", "净利率", "销售净利率", "销售净利率(%)", "sale_net_interest_ratio")
        )
        revenue = self.revenue.value
        profit = self.net_profit.value
        if reported.value is None and revenue not in (None, 0) and profit is not None:
            return ReportedMetric(
                profit / revenue * 100, _metric_sources(self.net_profit, self.revenue)
            )
        return reported.percentage()

    def _read_valuation(self, fields: FinancialFields) -> None:
        market = fields.market
        self.pe = read_quote_metric(market, ("pe_ttm", "pe", "市盈率"))
        self.pb = read_quote_metric(market, ("pb", "市净率"))
        self.ps = read_quote_metric(market, ("ps", "市销率"))
        self.peg = read_quote_metric(market, ("peg", "PEG值", "PEG"))
        self.dividend_yield = fields.number(
            ("dividend_yield", "dividend_yield_ttm", "股息率", "股息率TTM")
        ).percentage()
        self.pe_x_pb = self.pe * self.pb if self.pe is not None and self.pb is not None else None
        self.reported_ps = self.ps is not None
        revenue = self.revenue.value
        if self.ps is None and self.market_cap is not None and revenue not in (None, 0):
            self.ps = self.market_cap / revenue
        self.revenue_b = revenue / 10 if revenue is not None else None
        cash = self.cash.value
        self.cash_to_marketcap_ratio = (
            cash / self.market_cap if cash is not None and self.market_cap not in (None, 0) else None
        )

    def _read_ratios(self, fields: FinancialFields) -> None:
        self.roe = _read_roe(fields).percentage()
        debt_ratio = read_quote_metric(
            fields.financial,
            ("debt_ratio", "asset_liability_ratio", "debt_to_assets", "资产负债率"),
        )
        if debt_ratio is None:
            ratio = fields.number(
                (
                    "debt_ratio",
                    "asset_liability_ratio",
                    "assets_debt_ratio",
                    "资产负债率",
                    "资产负债率(%)",
                )
            )
        else:
            ratio = ReportedMetric(debt_ratio, "financial_abstract")
        self.debt_ratio = ratio.percentage()

    def _read_growth(self, fields: FinancialFields) -> None:
        financial = fields.financial
        revenue_growth = read_quote_metric(
            financial,
            ("revenue_growth_yoy", "revenue_growth", "revenue_yoy", "营收同比"),
        )
        revenue_growth_source = (
            str(financial.get("revenue_growth_source") or "financial_abstract")
            if revenue_growth is not None
            else None
        )
        self.revenue_growth_period = str(financial.get("revenue_growth_period") or "").strip() or None
        self.revenue_growth_basis = str(financial.get("revenue_growth_basis") or "").strip() or None
        if revenue_growth is None:
            revenue_growth, revenue_growth_source = fields.number(
                (
                    "revenue_growth",
                    "revenue_yoy",
                    "营收同比",
                    "营业总收入同比增长率",
                    "主营业务收入增长率(%)",
                    "calculate_operating_income_total_yoy_growth_ratio",
                )
            )
        profit_growth = read_quote_metric(financial, ("profit_growth", "net_profit_yoy", "净利润同比"))
        profit_growth_source = "financial_abstract" if profit_growth is not None else None
        if profit_growth is None:
            profit_growth, profit_growth_source = fields.number(
                (
                    "profit_growth",
                    "net_profit_yoy",
                    "净利润同比",
                    "净利润同比增长率",
                    "净利润增长率(%)",
                    "calculate_parent_holder_net_profit_yoy_growth_ratio",
                )
            )
        self.revenue_growth = ReportedMetric(revenue_growth, revenue_growth_source).percentage()
        self.profit_growth = ReportedMetric(profit_growth, profit_growth_source).percentage()

    def _read_cash_flow(self, fields: FinancialFields) -> None:
        self.latest_period_revenue = fields.amount(("operating_income_total",))
        self.research_expense = fields.amount(
            ("research_and_development_expenses", "research_expense", "研发费用")
        )
        expense = self.research_expense.value
        revenue = self.latest_period_revenue.value
        self.rd_intensity = (
            expense / revenue * 100 if expense is not None and revenue not in (None, 0) else None
        )
        self.capital_expenditure = fields.amount(
            ("pay_fixed_assets_etc_cash", "capital_expenditure", "capex", "购建固定资产支付的现金")
        )
        ocf = self.operating_cash_flow.value
        capex = self.capital_expenditure.value
        self.panel_fcf = self.fcf
        if ocf is not None and capex is not None:
            sources = _metric_sources(self.operating_cash_flow, self.capital_expenditure)
            self.panel_fcf = ReportedMetric(ocf - capex, sources)
        fcf = self.panel_fcf.value
        self.fcf_margin = fcf / revenue * 100 if fcf is not None and revenue not in (None, 0) else None

    def values(self) -> dict[str, float | str | None]:
        return {
            "price": self.price,
            "market_cap_yi": self.market_cap,
            "market_cap": self.market_cap * 100000000 if self.market_cap is not None else None,
            "shares_outstanding_yi": self.shares,
            "revenue_latest_yi": self.revenue.value,
            "net_profit_latest_yi": self.net_profit.value,
            "fcf_latest_yi": self.fcf.value,
            "operating_cash_flow_yi": self.operating_cash_flow.value,
            "ocf_to_net_income_ratio": self.ocf_to_net_income_ratio.value,
            "total_assets_yi": self.total_assets.value,
            "total_liabilities_yi": self.total_liabilities.value,
            "cash_yi": self.cash.value,
            "equity_yi": self.equity.value,
            "total_debt_yi": self.total_debt.value,
            "ebitda_yi": self.ebitda.value,
            "eps": self.eps.value,
            "net_margin": self.net_margin.value,
            "pe": self.pe,
            "pe_ttm": self.pe,
            "pb": self.pb,
            "ps": self.ps,
            "peg": self.peg,
            "dividend_yield": self.dividend_yield.value,
            "pe_x_pb": self.pe_x_pb,
            "roe": self.roe.value,
            "roe_latest": self.roe.value,
            "debt_ratio": self.debt_ratio.value,
            "revenue_growth": self.revenue_growth.value,
            "revenue_growth_latest": self.revenue_growth.value,
            "rev_growth_yoy": self.revenue_growth.value,
            "revenue_growth_period": self.revenue_growth_period,
            "revenue_growth_basis": self.revenue_growth_basis,
            "revenue_growth_source": self.revenue_growth.source,
            "revenue_growth_3y_cagr": self.history.revenue_growth_3y_cagr,
            "rev_growth_3y": self.history.revenue_growth_3y_cagr,
            "rev_growth_3y_pct": self.history.revenue_growth_3y_cagr,
            "profit_growth": self.profit_growth.value,
            "net_profit_growth_latest": self.profit_growth.value,
            "net_profit_growth_3y": self.history.net_profit_growth_3y,
            "gross_margin": self.gross_margin.value,
            "current_ratio": self.current_ratio.value,
            "rd_intensity": self.rd_intensity,
            "fcf_margin": self.fcf_margin,
            "fcf_positive": self.panel_fcf.value > 0 if self.panel_fcf.value is not None else None,
            "revenue_b": self.revenue_b,
            "rev": self.revenue_b,
            "cash_to_marketcap_ratio": self.cash_to_marketcap_ratio,
        }

    def sources(self, market_source: bool) -> dict[str, str]:
        sources = {
            key: source
            for key, source in {
                "revenue_latest_yi": self.revenue.source,
                "net_profit_latest_yi": self.net_profit.source,
                "fcf_latest_yi": self.fcf.source,
                "operating_cash_flow_yi": self.operating_cash_flow.source,
                "ocf_to_net_income_ratio": self.ocf_to_net_income_ratio.source,
                "total_assets_yi": self.total_assets.source,
                "total_liabilities_yi": self.total_liabilities.source,
                "cash_yi": self.cash.source,
                "equity_yi": self.equity.source,
                "total_debt_yi": self.total_debt.source,
                "ebitda_yi": self.ebitda.source,
                "eps": self.eps.source,
                "net_margin": self.net_margin.source,
                "roe": self.roe.source,
                "roe_latest": self.roe.source,
                "debt_ratio": self.debt_ratio.source,
                "revenue_growth": self.revenue_growth.source,
                "revenue_growth_latest": self.revenue_growth.source,
                "rev_growth_yoy": self.revenue_growth.source,
                "revenue_growth_period": self.revenue_growth.source,
                "revenue_growth_basis": self.revenue_growth.source,
                "revenue_growth_source": self.revenue_growth.source,
                "profit_growth": self.profit_growth.source,
                "net_profit_growth_latest": self.profit_growth.source,
                "gross_margin": self.gross_margin.source,
                "current_ratio": self.current_ratio.source,
                "rd_intensity": _metric_sources(self.research_expense, self.latest_period_revenue),
                "fcf_margin": self.panel_fcf.source,
                "fcf_positive": self.panel_fcf.source,
                **self.history.sources(),
                "dividend_yield": self.dividend_yield.source,
            }.items()
            if source
        }
        if market_source:
            sources.update(
                {
                    "price": "market_snapshot",
                    "pe": "market_snapshot",
                    "pb": "market_snapshot",
                    "market_cap_yi": "market_snapshot",
                    "pct_change": "market_snapshot",
                    "pe_ttm": "market_snapshot",
                    "ps": "market_snapshot"
                    if self.reported_ps
                    else "+".join(item for item in ("market_snapshot", self.revenue.source) if item),
                    "peg": "market_snapshot",
                    "pe_x_pb": "market_snapshot",
                    "cash_to_marketcap_ratio": "+".join(
                        item for item in (self.cash.source, "market_snapshot") if item
                    ),
                }
            )
        return sources

    def assumptions(self) -> list[str]:
        return [item for item in (self.debt_derivation, self.ocf_ratio_derivation) if item]

    def derivations(self) -> list[str]:
        derivations = []
        if self.fcf_margin is not None and self.capital_expenditure.value is not None:
            derivations.append(
                "fcf_margin=(operating_cash_flow-capital_expenditure)/same_period_revenue*100"
            )
        if self.rd_intensity is not None:
            derivations.append("rd_intensity=research_and_development_expenses/same_period_revenue*100")
        if self.pe_x_pb is not None:
            derivations.append("pe_x_pb=pe_ttm*pb")
        if self.ps is not None and not self.reported_ps:
            derivations.append("ps=market_cap/revenue")
        if self.cash_to_marketcap_ratio is not None:
            derivations.append("cash_to_marketcap_ratio=cash/market_cap")
        if self.history.revenue_growth_3y_cagr is not None:
            derivations.append("revenue_growth_3y_cagr=(revenue_t/revenue_t_minus_3)^(1/3)-1")
        if self.history.net_profit_growth_3y is not None:
            derivations.append("net_profit_growth_3y=(profit_t/profit_t_minus_3)^(1/3)-1")
        if self.history.pe_quantile_5y is not None:
            derivations.append("pe_quantile_5y=empirical_percentile_of_positive_daily_pe_ttm")
        return derivations
