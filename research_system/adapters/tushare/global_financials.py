"""Source priority for annual facts used inside native global-peer comparisons.

Discovery still uses Yahoo's industry universe. Once an issuer is known, the
supported statement facts are acquired independently before Yahoo fills holes.
Amounts retain their reporting currency; parent-only profit is not silently
substituted for the global comparison's net-income field.
"""

from __future__ import annotations

import re
from copy import deepcopy
from datetime import date
from typing import TYPE_CHECKING, NamedTuple, TypedDict, cast

from research_system.adapters.tushare.client import create_tushare_client
from research_system.adapters.tushare.queries import (
    QUERY_ERRORS,
    Rows,
    record_query_failure,
)
from research_system.common.numbers import to_float
from research_system.common.timeutil import parse_date_prefix_iso

if TYPE_CHECKING:
    from research_system.adapters.vendors.tushare_adapter_config import EndpointSettings
    from research_system.adapters.vendors.tushare_dimension_router import (
        DimensionQueries,
    )


class AnnualFacts(TypedDict, total=False):
    symbol: str | None
    basis: str
    source: str
    currency: object
    periods: dict[str, dict[str, object]]
    field_provenance: dict[str, dict[str, object]]
    source_trace: Rows


class _Statement(NamedTuple):
    api: str
    fields: dict[str, str]
    rows: Rows
    currency: str | None


_DOMESTIC_STATEMENTS = (
    (
        "income",
        {"revenue": "revenue", "n_income": "net_income", "operate_profit": "operating_income"},
    ),
    ("balancesheet", {"total_hldr_eqy_exc_min_int": "equity"}),
    (
        "cashflow",
        {"n_cashflow_act": "operating_cash_flow", "c_pay_acq_const_fiolta": "capital_expenditure"},
    ),
)


def merge_annual_facts(
    primary: AnnualFacts | None, secondary: AnnualFacts | None, *, provider: str
) -> AnnualFacts:
    """Keep the first reported amount for each period, field and currency."""
    out: AnnualFacts = deepcopy(primary) if primary is not None else {}
    if secondary is None or not secondary.get("periods"):
        return out
    currency = secondary.get("currency")
    if not currency or out.get("currency") and out["currency"] != currency:
        return out
    out.setdefault("currency", currency)
    out.setdefault("symbol", secondary.get("symbol"))
    out.setdefault("basis", "annual")
    out.setdefault("source", secondary.get("source") or provider)
    provenance = out.setdefault("field_provenance", {})
    sources = secondary.get("field_provenance")
    periods = out.setdefault("periods", {})
    for period, fields in secondary["periods"].items():
        retained = periods.setdefault(period, {})
        for field, value in fields.items():
            if to_float(value) is None or to_float(retained.get(field)) is not None:
                continue
            retained[field] = value
            key = f"periods.{period}.{field}"
            evidence = sources.get(key) if sources else None
            provenance[key] = (
                deepcopy(evidence)
                if evidence
                else {
                    "provider": provider,
                    "origin": "direct",
                    "source_interface": secondary.get("source"),
                }
            )
    for period, amounts in periods.items():
        _derive_annual_metrics(period, amounts, provenance)
    return out


def _derive_annual_metrics(
    period: str, fields: dict[str, object], provenance: dict[str, dict[str, object]]
) -> None:
    # Recompute ratios from retained amounts, which can come from different providers.
    from research_system.adapters.vendors.uzi_global_peer_adapter import (
        calculate_peer_ratio,
    )

    for field, num, den in (
        ("gross_margin", "gross_profit", "revenue"),
        ("operating_margin", "operating_income", "revenue"),
        ("net_margin", "net_income", "revenue"),
        ("roe", "net_income", "equity"),
    ):
        value = calculate_peer_ratio(fields.get(num), fields.get(den))
        if value is not None:
            fields[field] = value
            provenance[f"periods.{period}.{field}"] = {
                "origin": "derived",
                "method": f"{num}/{den}*100",
                "source_fields": [f"periods.{period}.{num}", f"periods.{period}.{den}"],
            }
    ocf, capex = (
        to_float(fields.get("operating_cash_flow")),
        to_float(fields.get("capital_expenditure")),
    )
    if ocf is not None and capex is not None:
        fields["free_cash_flow"] = ocf - abs(capex)
        provenance[f"periods.{period}.free_cash_flow"] = {
            "origin": "derived",
            "method": "operating_cash_flow-abs(capital_expenditure)",
            "source_fields": [
                f"periods.{period}.operating_cash_flow",
                f"periods.{period}.capital_expenditure",
            ],
        }


def _domestic_statements(query: DimensionQueries, symbol: str, start: str) -> list[_Statement]:
    from research_system.adapters.vendors.tushare_dimension_router import (
        select_visible_rows,
    )

    tables = []
    for api, mapping in _DOMESTIC_STATEMENTS:
        rows = select_visible_rows(
            query.rows(
                api,
                ts_code=symbol,
                start_date=start,
                end_date=query.target.strftime("%Y%m%d"),
                optional=True,
            ),
            query.target,
            "end_date",
            published=True,
        )
        annual = [
            row
            for row in rows
            if row.get("ts_code") == symbol
            and str(row.get("end_date")).endswith("1231")
            and str(row.get("report_type") or "1") in {"1", "4"}
        ]
        tables.append(_Statement(api, mapping, annual, "CNY"))
    return tables


def _foreign_statement(
    query: DimensionQueries, route: tuple[str, str], start: str, historical: bool
) -> _Statement:
    from research_system.adapters.vendors.tushare_foreign_equity_adapter import (
        fetch_financial_rows,
        is_annual_report,
        parse_foreign_report_day,
    )

    market, code = route
    api, rows = fetch_financial_rows(query, code, market, historical)
    # The foreign reader has already excluded every row without a parseable period.
    first = cast(date, parse_foreign_report_day(start))
    annual = [
        row
        for row in rows
        if is_annual_report(row) and cast(date, parse_foreign_report_day(row["end_date"])) >= first
    ]
    mapping = {"operate_income": "revenue", "gross_profit": "gross_profit"}
    if market == "HK":
        mapping.update(
            operate_profit="operating_income",
            total_parent_equity="equity",
            netcash_operate="operating_cash_flow",
        )
    return _Statement(api, mapping, annual, None)


def _publication(row: dict[str, object]) -> object:
    return row.get("notice_date") or row.get("f_ann_date") or row.get("ann_date")


def _statement_facts(
    symbol: str, provider: str, tables: list[_Statement], market: str
) -> AnnualFacts:
    from research_system.adapters.vendors.tushare_foreign_equity_adapter import (
        normalize_report_currency,
    )

    data: AnnualFacts = {
        "symbol": symbol,
        "basis": "annual",
        "source": provider,
        "periods": {},
        "field_provenance": {},
    }
    for api, mapping, rows, known_currency in tables:
        for row in sorted(rows, key=lambda r: str(_publication(r) or "")):
            currency = known_currency or normalize_report_currency(
                row.get("currency_abbr") or row.get("currency")
            )
            if not currency or data.get("currency") and data["currency"] != currency:
                continue
            data.setdefault("currency", currency)
            period = parse_date_prefix_iso(row.get("financial_date") or row["end_date"])
            for source, field in mapping.items():
                value = to_float(row.get(source))
                if value is None:
                    continue
                data["periods"].setdefault(period, {})[field] = value
                data["field_provenance"][f"periods.{period}.{field}"] = {
                    "provider": provider,
                    "origin": "direct",
                    "source_interface": api,
                    "source_fields": [source, "end_date", "currency"],
                    "publication": _publication(row),
                    "publication_basis": "disclosed"
                    if market in {"A", "US"}
                    else "current_snapshot",
                }
            if market == "A" and api == "income":
                revenue, cost = to_float(row.get("revenue")), to_float(row.get("oper_cost"))
                if revenue is not None and cost is not None:
                    data["periods"].setdefault(period, {})["gross_profit"] = revenue - cost
                    data["field_provenance"][f"periods.{period}.gross_profit"] = {
                        "provider": provider,
                        "origin": "derived",
                        "source_interface": "income",
                        "source_fields": ["revenue", "oper_cost"],
                        "method": "revenue-oper_cost",
                        "accounting_basis": "PRC_consolidated_annual_statement",
                    }
    return data


def collect_preferred_global_financials(
    symbol: str,
    years: int = 6,
    *,
    settings: EndpointSettings | None = None,
    as_of_date: date | str | None = None,
    trace: Rows | None = None,
    deadline: float | None = None,
) -> AnnualFacts:
    from research_system.adapters.vendors.tushare_dimension_router import (
        DimensionQueries,
    )
    from research_system.adapters.vendors.tushare_foreign_equity_adapter import (
        classify_foreign_ticker,
    )
    from research_system.configuration import Settings

    normalized = str(symbol).upper().replace(".SS", ".SH")
    is_a = bool(re.fullmatch(r"\d{6}\.(SH|SZ|BJ)", normalized))
    foreign = classify_foreign_ticker(normalized) if not is_a else None
    if not is_a and not foreign:
        return {}
    settings = settings or Settings.from_env()
    target = date.fromisoformat(str(as_of_date)[:10]) if as_of_date else date.today()
    start = f"{target.year - max(2, min(int(years), 10))}0101"
    attempts = trace if trace is not None else []
    merged: AnnualFacts = {}
    for provider, token, endpoint in (
        ("tushare_proxy", settings.tushare_proxy_token, settings.tushare_proxy_url),
        ("tushare", settings.tushare_token, None),
    ):
        if not token or provider == "tushare_proxy" and not endpoint:
            continue
        try:
            client = create_tushare_client(
                token,
                endpoint=endpoint,
                timeout=settings.tushare_request_timeout_seconds,
                source_id=provider,
            )
            q = DimensionQueries(client, target)
            if deadline is not None:
                q.deadline = min(q.deadline, float(deadline))
            if foreign is None:
                tables = _domestic_statements(q, normalized, start)
                market = "A"
            else:
                tables = [_foreign_statement(q, foreign, start, as_of_date is not None)]
                market = foreign[0]
            data = _statement_facts(symbol, provider, tables, market)
            merged = merge_annual_facts(merged, data, provider=provider)
            attempts.append(
                {
                    "source_id": provider,
                    "dimension": "4_peers.global_peer_comparison.financials",
                    "symbol": symbol,
                    "status": "available" if data["periods"] else "data_gap",
                    "interfaces": q.interfaces,
                    "interface_errors": q.errors,
                }
            )
        except QUERY_ERRORS as exc:
            record_query_failure(exc)
            attempts.append(
                {
                    "source_id": provider,
                    "dimension": "4_peers.global_peer_comparison.financials",
                    "symbol": symbol,
                    "status": "provider_unavailable",
                    "error_type": type(exc).__name__,
                }
            )
    return merged
