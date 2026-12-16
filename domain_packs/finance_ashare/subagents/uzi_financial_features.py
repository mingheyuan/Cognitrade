"""Read reported UZI financial metrics and their time series in source order."""

from __future__ import annotations

import re
from collections.abc import Callable, Iterable, Mapping
from typing import NamedTuple, cast

from domain_packs.finance_ashare.subagents.uzi_kline_features import read_quote_metric
from research_system.common.numbers import parse_percentage_points


class ReportedMetric(NamedTuple):
    value: float | None
    source: str | None


class FinancialHistory(NamedTuple):
    revenue_growth_3y_cagr: float | None
    net_profit_growth_3y: float | None
    roe_5y_min: float | None
    roe_5y_above_15: int | None
    consecutive_profit_years: int | None
    pe_quantile_5y: float | None


def parse_financial_section(facts: Mapping[str, object], *names: str) -> dict[str, object]:
    """The first dictionary takes precedence even when its contents are empty."""
    for name in names:
        value = facts.get(name)
        if isinstance(value, dict):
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
