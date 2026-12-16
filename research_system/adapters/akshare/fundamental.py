"""AKShare financial statements as known at the requested cutoff."""

from __future__ import annotations

from collections.abc import Callable, Hashable, Mapping
from datetime import date, datetime
from typing import Protocol, TypedDict, TypeVar, cast

import akshare
import pandas as pd
import requests

from research_system.adapters.akshare import client
from research_system.adapters.akshare.banking import (
    BankMeasures,
    BankPeers,
    FinancialMetric,
    MetricTable,
    PeerComparison,
    compare_bank_peers,
    comparison_ratio,
    derive_bank_proxies,
    parse_bank_number,
    parse_bank_peers,
    select_bank_measures,
)
from research_system.adapters.akshare.mapping import (
    coerce_numeric,
    normalize_ashare_symbol,
    normalize_row,
    normalize_value,
)
from research_system.adapters.akshare.queries import (
    call_with_retry,
    record_table_failure,
)
from research_system.common.timeutil import parse_date_object
from research_system.contracts.providers import ProviderError


class FinancialSource(Protocol):
    def stock_financial_abstract_ths(self, *, symbol: str, indicator: str) -> pd.DataFrame: ...
    def stock_financial_analysis_indicator(self, *, symbol: str, start_year: str) -> pd.DataFrame: ...
    def stock_individual_info_em(self, *, symbol: str) -> pd.DataFrame: ...
    def stock_zh_growth_comparison_em(self, *, symbol: str) -> pd.DataFrame: ...
    def stock_zh_dupont_comparison_em(self, *, symbol: str) -> pd.DataFrame: ...


ak = cast(FinancialSource, akshare)
_Result = TypeVar("_Result")


class FundamentalSnapshot(TypedDict):
    symbol: str
    info: dict[str, object]
    financial_abstract: dict[str, object]
    financial_abstract_history: list[dict[str, object]]
    financial_analysis: dict[str, object]
    financial_abstract_new: dict[str, FinancialMetric]
    financial_benefit_new: dict[str, FinancialMetric]
    financial_debt_new: dict[str, FinancialMetric]
    financial_cash_new: dict[str, FinancialMetric]
    financial_health: dict[str, object]
    banking_metrics: dict[str, object]
    bank_peer_comparison: dict[str, BankPeers]
    data_gap: list[str]


def _read_optional_table(table: str, fetch: Callable[[], _Result]) -> _Result | None:
    try:
        result = call_with_retry(fetch, retries=2, delay_seconds=0.5)
    except (ProviderError, OSError) as exc:
        record_table_failure(table, exc)
        result = None
    return result


def _parse_balance_sheet(ordered: pd.DataFrame) -> dict[str, object]:
    date_column = next(
        (column for column in ("REPORT_DATE", "REPORTDATE", "NOTICE_DATE") if column in ordered.columns),
        None,
    )
    if date_column is not None:
        ordered = ordered.sort_values(date_column)
    latest = ordered.iloc[-1]
    mapping = {
        "MONETARYFUNDS": "cash",
        "TOTAL_LIABILITIES": "total_liabilities",
        "TOTAL_PARENT_EQUITY": "equity",
        "TOTAL_ASSETS": "total_assets",
        "TOTAL_DEBT": "total_debt",
    }
    result: dict[str, object] = {}
    for source_key, target_key in mapping.items():
        value = coerce_numeric(latest.get(source_key))
        if value is not None:
            result[target_key] = value
    # UZI's latest upstream bridge uses TOTAL_LIABILITIES when the vendor
    # does not publish a dedicated interest-bearing TOTAL_DEBT field. Keep
    # the source fact and disclose the proxy instead of silently treating
    # missing debt as zero.
    if result.get("total_debt") is None and result.get("total_liabilities") is not None:
        result["total_debt"] = result["total_liabilities"]
        result["total_debt_basis"] = "total_liabilities_proxy"
    report_date = normalize_value(latest[date_column]) if date_column is not None else None
    if report_date:
        result["report_date"] = report_date
    result["source"] = "akshare.stock_balance_sheet_by_report_em"
    return result


class AkShareFundamentalAdapter:
    vendor_name = "akshare"

    def get_fundamental_snapshot(
        self, *, symbol: str, as_of_date: date | None = None
    ) -> FundamentalSnapshot:
        abstract_df = client.call_with_retry(
            lambda: ak.stock_financial_abstract_ths(symbol=symbol, indicator="鎸夋姤鍛婃湡")
        )
        if not abstract_df.empty and as_of_date is not None:
            abstract_df = self._filter_frame_as_of(abstract_df, as_of_date)
        analysis_df = self._optional_statement(
            _read_optional_table(
                "financial_analysis",
                lambda: ak.stock_financial_analysis_indicator(
                    symbol=symbol, start_year=str((as_of_date or date.today()).year - 6)
                ),
            ),
            as_of_date,
        )
        tables = [
            self._optional_statement(self._try_get_new_metric_frame(name, symbol), as_of_date)
            for name in (
                "stock_financial_abstract_new_ths",
                "stock_financial_benefit_new_ths",
                "stock_financial_debt_new_ths",
                "stock_financial_cash_new_ths",
            )
        ]
        balance_sheet_payload, balance_sheet_gap = self._try_get_balance_sheet(
            symbol, as_of_date=as_of_date
        )
        abstract_payload: dict[str, object] = {}
        abstract_history: list[dict[str, object]] = []
        if not abstract_df.empty:
            abstract_payload = normalize_row(abstract_df.iloc[-1].to_dict())
            abstract_history = [normalize_row(row) for row in abstract_df.to_dict("records")]

        info_payload, info_gap = self._try_get_individual_info(symbol)
        analysis_payload = self._latest_record(analysis_df)
        abstract_new_payload, benefit_new_payload, debt_new_payload, cash_new_payload = (
            self._latest_metric_values(frame) for frame in tables
        )
        banking_metrics = self._extract_banking_metrics(
            abstract_payload=abstract_payload,
            analysis_payload=analysis_payload,
            abstract_new_payload=abstract_new_payload,
            benefit_new_payload=benefit_new_payload,
            debt_new_payload=debt_new_payload,
            cash_new_payload=cash_new_payload,
        )
        comparison: dict[str, BankPeers] = {}
        if banking_metrics["is_bank_like"] and as_of_date is None:
            comparison = self._add_current_bank_measures(symbol, banking_metrics)
        if not info_payload and not abstract_payload and not analysis_payload:
            raise ValueError(f"no fundamental data returned for symbol {symbol}")

        return {
            "symbol": symbol,
            "info": info_payload,
            "financial_abstract": abstract_payload,
            "financial_abstract_history": abstract_history,
            "financial_analysis": analysis_payload,
            "financial_abstract_new": abstract_new_payload,
            "financial_benefit_new": benefit_new_payload,
            "financial_debt_new": debt_new_payload,
            "financial_cash_new": cash_new_payload,
            "financial_health": balance_sheet_payload,
            "banking_metrics": banking_metrics,
            "bank_peer_comparison": comparison,
            "data_gap": [gap for gap in (info_gap, balance_sheet_gap) if gap],
        }

    def _add_current_bank_measures(
        self, symbol: str, metrics: dict[str, object]
    ) -> dict[str, BankPeers]:
        growth = _read_optional_table(
            "bank_growth",
            lambda: ak.stock_zh_growth_comparison_em(symbol=self._comparison_symbol(symbol)),
        )
        dupont = _read_optional_table(
            "bank_dupont",
            lambda: ak.stock_zh_dupont_comparison_em(symbol=self._comparison_symbol(symbol)),
        )
        valuation = _read_optional_table(
            "bank_valuation", lambda: self._fetch_bank_peer_valuation_comparison(symbol)
        )
        special = _read_optional_table(
            "bank_indicators", lambda: self._fetch_bank_special_indicators(symbol)
        )
        if special is not None:
            metrics.update({key: value for key, value in special.items() if value is not None})
        peers = self._extract_bank_peer_comparison(
            symbol=symbol, growth_frame=growth, dupont_frame=dupont, valuation_frame=valuation
        )
        metrics.update({key: value for key, value in peers["metrics"].items() if value is not None})
        return peers["comparison"]

    def _try_get_balance_sheet(
        self, symbol: str, *, as_of_date: date | None = None
    ) -> tuple[dict[str, object], str | None]:
        # The optional balance sheet endpoint varies by SDK release.
        fetcher = getattr(ak, "stock_balance_sheet_by_report_em", None)
        if not callable(fetcher):
            return {}, "balance_sheet_provider_missing"
        frame: pd.DataFrame | None
        try:
            frame = call_with_retry(
                lambda: fetcher(symbol=self._comparison_symbol(symbol)),
                retries=1,
                delay_seconds=0.5,
            )
        except (ProviderError, OSError) as exc:
            record_table_failure("balance_sheet", exc)
            return {}, "balance_sheet_unavailable"
        if frame is None or getattr(frame, "empty", True):
            return {}, "balance_sheet_missing"
        ordered = frame
        if as_of_date is not None:
            ordered = self._filter_frame_as_of(frame, as_of_date)
            if ordered.empty:
                return {}, "balance_sheet_not_published_by_cutoff"
        return _parse_balance_sheet(ordered), None

    def _try_get_individual_info(self, symbol: str) -> tuple[dict[str, object], str | None]:
        try:
            info_df = call_with_retry(
                lambda: ak.stock_individual_info_em(symbol=symbol),
                retries=2,
                delay_seconds=0.5,
            )
        except (ProviderError, OSError) as exc:
            record_table_failure("individual_info", exc)
            return {}, "individual_info_unavailable"

        info_payload: dict[str, object] = {}
        if info_df.empty:
            return info_payload, "individual_info_missing"

        item_column = "item" if "item" in info_df.columns else info_df.columns[0]
        value_column = "value" if "value" in info_df.columns else info_df.columns[-1]
        for _, row in info_df.iterrows():
            key = str(row[item_column])
            value = row[value_column]
            info_payload[key] = normalize_value(value)
        return info_payload, None

    def _try_get_new_metric_frame(self, func_name: str, symbol: str) -> pd.DataFrame | None:
        # Separate THS metric endpoints are optional in the installed SDK.
        func = getattr(ak, func_name, None)
        if func is None:
            return None
        return _read_optional_table(
            "financial_metric", lambda: func(symbol=symbol, indicator="按报告期")
        )

    def _fetch_bank_peer_valuation_comparison(self, symbol: str) -> pd.DataFrame:
        comparison_symbol = self._comparison_symbol(symbol)
        url = "https://datacenter.eastmoney.com/securities/api/data/v1/get"
        params = {
            "reportName": "RPT_PCF10_INDUSTRY_CVALUE",
            "columns": "ALL",
            "quoteColumns": "",
            "filter": f'(SECUCODE="{comparison_symbol[2:]}.{comparison_symbol[:2]}")',
            "pageNumber": "",
            "pageSize": "",
            "sortTypes": "1",
            "sortColumns": "PAIMING",
            "source": "HSF10",
            "client": "PC",
        }
        response = requests.get(url, params=params, timeout=20)
        response.raise_for_status()
        rows = response.json().get("result", {}).get("data")
        if not rows:
            return pd.DataFrame()
        normalized_rows = [
            {
                "代码": normalize_value(row.get("CORRE_SECURITY_CODE")),
                "简称": normalize_value(row.get("CORRE_SECURITY_NAME")),
                "市净率MRQ排名": normalize_value(row.get("PAIMING")),
                "市净率MRQ": normalize_value(row.get("PB_MRQ")),
                "市盈率TTM": normalize_value(row.get("PE_TTM")),
                "PEG": normalize_value(row.get("PEG")),
                "PB_24A": normalize_value(row.get("PB")),
                "TOTAL_COUNT": normalize_value(row.get("TOTAL_COUNT")),
            }
            for row in rows
        ]
        return pd.DataFrame(normalized_rows)

    def _fetch_bank_special_indicators(self, symbol: str) -> BankMeasures:
        comparison_symbol = self._comparison_symbol(symbol)
        url = "https://emweb.securities.eastmoney.com/PC_HSF10/NewFinanceAnalysis/ZYZBAjaxNew"
        response = requests.get(url, params={"code": comparison_symbol, "type": "1"}, timeout=20)
        response.raise_for_status()
        rows = response.json().get("data")
        if not rows:
            return {}
        row = rows[0]
        return {
            "loan_to_deposit_ratio": parse_bank_number(row, "LTDRR"),
            "capital_adequacy_ratio": comparison_ratio(row, "NEWCAPITALADER"),
            "core_tier1_capital_adequacy_ratio": comparison_ratio(row, "HXYJBCZL"),
            "nonperforming_loan_ratio": comparison_ratio(row, "NONPERLOAN"),
            "provision_coverage_ratio": comparison_ratio(row, "BLDKBBL"),
            "net_interest_spread": comparison_ratio(row, "NET_INTEREST_SPREAD"),
            "net_interest_margin": comparison_ratio(row, "NET_INTEREST_MARGIN"),
            "total_deposits_balance": parse_bank_number(row, "TOTALDEPOSITS"),
            "gross_loans_balance": parse_bank_number(row, "GROSSLOANS"),
            "roe_report_period": comparison_ratio(row, "ROEJQ"),
        }

    def _latest_record(self, frame: pd.DataFrame | None) -> dict[str, object]:
        if frame is None:
            return {}
        latest = frame.iloc[-1].to_dict()
        return normalize_row(latest)

    def _latest_metric_values(self, frame: pd.DataFrame | None) -> dict[str, FinancialMetric]:
        if frame is None:
            return {}
        ordered = frame
        if "report_date" in ordered.columns:
            ordered = ordered.sort_values(by=["report_date", "quarter_name"], ascending=[True, True])
        latest_by_metric: dict[str, FinancialMetric] = {}
        for _, row in ordered.iterrows():
            metric_name = str(row.get("metric_name") or "").strip()
            if not metric_name:
                continue
            latest_by_metric[metric_name] = {
                "value": normalize_value(row.get("value")),
                "single": normalize_value(row.get("single")),
                "yoy": normalize_value(row.get("yoy")),
                "mom": normalize_value(row.get("mom")),
                "single_yoy": normalize_value(row.get("single_yoy")),
                "report_date": normalize_value(row.get("report_date")),
                "quarter_name": normalize_value(row.get("quarter_name")),
            }
        return latest_by_metric

    @classmethod
    def _optional_statement(
        cls, frame: pd.DataFrame | None, as_of_date: date | None
    ) -> pd.DataFrame | None:
        # The SDK may omit an optional table or return a non-tabular missing value.
        if frame is None or getattr(frame, "empty", True):
            return None
        if as_of_date is None:
            return frame
        visible = cls._filter_frame_as_of(frame, as_of_date)
        return None if visible.empty else visible

    @classmethod
    def _filter_frame_as_of(cls, frame: pd.DataFrame, as_of_date: date) -> pd.DataFrame:
        """Keep only facts visible by the requested point in time."""

        filtered = frame.copy()
        publication_columns = (
            "NOTICE_DATE",
            "ANN_DATE",
            "ann_date",
            "公告日期",
            "发布日期",
            "pubDate",
        )
        report_columns = (
            "REPORT_DATE",
            "REPORTDATE",
            "report_date",
            "end_date",
            "statDate",
            "报告期",
            "报告日期",
        )
        selected_column = next(
            (column for column in publication_columns if column in filtered.columns),
            None,
        ) or next(
            (column for column in report_columns if column in filtered.columns),
            None,
        )
        if selected_column is not None:
            publication_date = selected_column in publication_columns
            parsed = filtered[selected_column].map(
                lambda value: cls._visible_date(value, publication_date=publication_date)
            )
            filtered = filtered[parsed.map(lambda value: value is not None and value <= as_of_date)]

        keep_columns: list[Hashable] = []
        for column in filtered.columns:
            parsed_column = cls._calendar_date(column)
            if parsed_column is None or parsed_column <= as_of_date:
                keep_columns.append(column)
        return filtered.loc[:, keep_columns]

    @staticmethod
    def _calendar_date(value: object) -> date | None:
        day = parse_date_object(value)
        if day is not None:
            return day
        text = str(value or "").strip().replace("/", "-")
        for fmt, width in (
            ("%Y-%m-%d", 10),
            ("%Y%m%d", 8),
            ("%Y-%m", 7),
            ("%Y", 4),
        ):
            try:
                parsed = datetime.strptime(text[:width], fmt).date()
            except ValueError:
                # Labels can carry a day, a compact date, a month or only a year.
                parsed = None
            else:
                break
        return parsed

    @classmethod
    def _visible_date(cls, value: object, *, publication_date: bool) -> date | None:
        text = str(value or "").strip()
        if text.isdigit() and len(text) == 4:
            year = int(text)
            return date(year, 12, 31) if publication_date else date(year + 1, 4, 30)
        resolved = cls._calendar_date(value)
        if resolved is None or publication_date:
            return resolved
        month_day = (resolved.month, resolved.day)
        if month_day <= (3, 31):
            return date(resolved.year, 4, 30)
        if month_day <= (6, 30):
            return date(resolved.year, 8, 31)
        if month_day <= (9, 30):
            return date(resolved.year, 10, 31)
        return date(resolved.year + 1, 4, 30)

    def _extract_bank_peer_comparison(
        self,
        *,
        symbol: str,
        growth_frame: pd.DataFrame | None,
        dupont_frame: pd.DataFrame | None,
        valuation_frame: pd.DataFrame | None,
    ) -> PeerComparison:
        growth = parse_bank_peers(growth_frame, symbol)
        dupont = parse_bank_peers(dupont_frame, symbol)
        valuation = parse_bank_peers(valuation_frame, symbol)
        return {
            "metrics": compare_bank_peers(growth, dupont, valuation),
            "comparison": {"growth": growth, "dupont": dupont, "valuation": valuation},
        }

    def _extract_banking_metrics(
        self,
        *,
        abstract_payload: Mapping[str, object],
        analysis_payload: Mapping[str, object],
        abstract_new_payload: MetricTable,
        benefit_new_payload: MetricTable,
        debt_new_payload: MetricTable,
        cash_new_payload: MetricTable,
    ) -> dict[str, object]:
        metrics = select_bank_measures(
            abstract_payload,
            analysis_payload,
            abstract_new_payload,
            benefit_new_payload,
            debt_new_payload,
            cash_new_payload,
        )
        derive_bank_proxies(metrics, abstract_payload, analysis_payload)
        available_fields = sorted(key for key, value in metrics.items() if value is not None)
        is_bank_like = len(available_fields) >= 6 and any(
            metrics[key] is not None
            for key in (
                "deposits_and_deposits",
                "customer_loan_advance_net_addition",
                "customer_and_interbank_deposits_addition",
            )
        )
        return {**metrics, "available_fields": available_fields, "is_bank_like": is_bank_like}

    def _comparison_symbol(self, symbol: str) -> str:
        normalized = normalize_ashare_symbol(symbol)
        if normalized.startswith(("sh", "sz", "bj")) and len(normalized) > 2:
            return f"{normalized[:2].upper()}{normalized[2:]}"
        return str(symbol).strip().upper()
