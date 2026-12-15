"""Source priority for annual facts used inside native global-peer comparisons.

Discovery still uses Yahoo's industry universe. Once an issuer is known, the
supported statement facts are acquired independently before Yahoo fills holes.
Amounts retain their reporting currency; parent-only profit is not silently
substituted for the global comparison's net-income field.
"""
import re
from copy import deepcopy
from datetime import date

from research_system.adapters.tushare.queries import QUERY_ERRORS, record_query_failure
from research_system.common.numbers import to_float
from research_system.common.timeutil import parse_date_prefix_iso

from .tushare_client import create_tushare_client


def merge_annual_facts(primary, secondary, *, provider):
    """Fill identified (fiscal period, field) holes, only in the same currency."""
    from .uzi_global_peer_adapter import calculate_peer_ratio
    out = deepcopy(primary or {})
    other = secondary or {}
    if not other.get("periods"):
        return out
    currency = other.get("currency")
    if not currency or out.get("currency") and out["currency"] != currency:
        return out
    out.setdefault("currency", currency)
    out.setdefault("symbol", other.get("symbol"))
    out.setdefault("basis", "annual")
    out.setdefault("source", other.get("source") or provider)
    provenance = out.setdefault("field_provenance", {})
    for period, fields in other["periods"].items():
        retained = out.setdefault("periods", {}).setdefault(period, {})
        for field, value in fields.items():
            if to_float(value) is not None and to_float(retained.get(field)) is None:
                retained[field] = value
                key = f"periods.{period}.{field}"
                provenance[key] = deepcopy((other.get("field_provenance") or {}).get(key) or
                    {"provider": provider, "origin": "direct", "source_interface": other.get("source")})
    # Derived comparisons must reflect the retained higher-priority amounts,
    # not a lower source's ratio calculated from different original numbers.
    for period, fields in out.get("periods", {}).items():
        for field, num, den in (("gross_margin", "gross_profit", "revenue"),
                               ("operating_margin", "operating_income", "revenue"),
                               ("net_margin", "net_income", "revenue"), ("roe", "net_income", "equity")):
            value = calculate_peer_ratio(fields.get(num), fields.get(den))
            if value is not None:
                fields[field] = value
                provenance[f"periods.{period}.{field}"] = {"origin": "derived", "method": f"{num}/{den}*100",
                    "source_fields": [f"periods.{period}.{num}", f"periods.{period}.{den}"]}
        ocf, capex = to_float(fields.get("operating_cash_flow")), to_float(fields.get("capital_expenditure"))
        if ocf is not None and capex is not None:
            fields["free_cash_flow"] = ocf - abs(capex)
            provenance[f"periods.{period}.free_cash_flow"] = {"origin": "derived", "method": "operating_cash_flow-abs(capital_expenditure)",
                "source_fields": [f"periods.{period}.operating_cash_flow", f"periods.{period}.capital_expenditure"]}
    return out


def collect_preferred_global_financials(symbol, years=6, *, settings=None, as_of_date=None, trace=None, deadline=None):
    from research_system.runtime.platform.settings import Settings

    from .tushare_dimension_router import DimensionQueries, select_visible_rows
    from .tushare_foreign_equity_adapter import (
        classify_foreign_ticker,
        fetch_financial_rows,
        is_annual_report,
        normalize_report_currency,
        parse_foreign_report_day,
    )
    normalized = str(symbol).upper().replace(".SS", ".SH")
    is_a = bool(re.fullmatch(r"\d{6}\.(SH|SZ|BJ)", normalized))
    foreign = classify_foreign_ticker(normalized) if not is_a else None
    if not is_a and not foreign:
        return {}
    settings = settings or Settings.from_env()
    target = date.fromisoformat(str(as_of_date)[:10]) if as_of_date else date.today()
    start = f"{target.year - max(2, min(int(years), 10))}0101"
    attempts, merged = trace if trace is not None else [], {}
    for provider, token, endpoint in (("tushare_proxy", settings.tushare_proxy_token, settings.tushare_proxy_url),
                                      ("tushare", settings.tushare_token, None)):
        if not token or provider == "tushare_proxy" and not endpoint:
            continue
        q = None
        try:
            client = create_tushare_client(token, endpoint=endpoint, timeout=settings.tushare_request_timeout_seconds, source_id=provider)
            q = DimensionQueries(client, target)
            if deadline is not None:
                q.deadline = min(q.deadline, float(deadline))
            tables = []
            if is_a:
                for api, mapping in (("income", {"revenue": "revenue", "n_income": "net_income", "operate_profit": "operating_income"}),
                    ("balancesheet", {"total_hldr_eqy_exc_min_int": "equity"}),
                    ("cashflow", {"n_cashflow_act": "operating_cash_flow", "c_pay_acq_const_fiolta": "capital_expenditure"})):
                    rows = select_visible_rows(q.rows(api, ts_code=normalized, start_date=start, end_date=target.strftime("%Y%m%d"), optional=True), target, "end_date", published=True)
                    rows = [r for r in rows if r.get("ts_code") == normalized and str(r.get("end_date")).endswith("1231")
                            and str(r.get("report_type") or "1") in {"1", "4"}]
                    tables.append((api, mapping, rows, "CNY"))
            else:
                market, code = foreign
                api, rows = fetch_financial_rows(q, code, market, as_of_date is not None)
                rows = [r for r in rows if is_annual_report(r) and parse_foreign_report_day(r.get("end_date")) >= parse_foreign_report_day(start)]
                mapping = {"operate_income": "revenue", "gross_profit": "gross_profit"}
                if market == "HK":
                    mapping.update(operate_profit="operating_income", total_parent_equity="equity", netcash_operate="operating_cash_flow")
                tables.append((api, mapping, rows, None))
            data = {"symbol": symbol, "basis": "annual", "source": provider, "periods": {}, "field_provenance": {}}
            for api, mapping, rows, known_currency in tables:
                for row in sorted(rows, key=lambda r: str(r.get("notice_date") or r.get("f_ann_date") or r.get("ann_date") or "")):
                    currency = known_currency or normalize_report_currency(row.get("currency_abbr") or row.get("currency"))
                    if not currency or data.get("currency") and data["currency"] != currency:
                        continue
                    data.setdefault("currency", currency)
                    period = parse_date_prefix_iso(row.get("financial_date") or row["end_date"])
                    for source, field in mapping.items():
                        value = to_float(row.get(source))
                        if value is None:
                            continue
                        data["periods"].setdefault(period, {})[field] = value
                        data["field_provenance"][f"periods.{period}.{field}"] = {"provider": provider, "origin": "direct",
                            "source_interface": api, "source_fields": [source, "end_date", "currency"],
                            "publication": row.get("notice_date") or row.get("f_ann_date") or row.get("ann_date"),
                            "publication_basis": "disclosed" if is_a or foreign[0] == "US" else "current_snapshot"}
                    if is_a and api == "income":
                        revenue, cost = to_float(row.get("revenue")), to_float(row.get("oper_cost"))
                        if revenue is not None and cost is not None:
                            data["periods"].setdefault(period, {})["gross_profit"] = revenue - cost
                            data["field_provenance"][f"periods.{period}.gross_profit"] = {"provider": provider,
                                "origin": "derived", "source_interface": "income", "source_fields": ["revenue", "oper_cost"],
                                "method": "revenue-oper_cost", "accounting_basis": "PRC_consolidated_annual_statement"}
            merged = merge_annual_facts(merged, data, provider=provider)
            attempts.append({"source_id": provider, "dimension": "4_peers.global_peer_comparison.financials", "symbol": symbol,
                             "status": "available" if data["periods"] else "data_gap", "interfaces": q.interfaces, "interface_errors": q.errors})
        except QUERY_ERRORS as exc:
            record_query_failure(exc)
            attempts.append({"source_id": provider, "dimension": "4_peers.global_peer_comparison.financials", "symbol": symbol,
                             "status": "provider_unavailable", "error_type": type(exc).__name__})
    return merged
