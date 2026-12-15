"""Field-level valuation policy shared by live and historical acquisition."""
from __future__ import annotations

from datetime import date
from math import isfinite

from research_system.adapters.vendors.provider_execution import (
    RESPONSE_ERRORS,
    record_source_failure,
)

FIELDS = ("pe", "pb", "pe_quantile", "pb_quantile", "industry_pe", "dcf")
INDUSTRY_OBSERVATION = (
    "industry_pe", "industry_pb", "industry_valuation_date", "industry_valuation_basis",
    "industry_pe_fallback_reason", "industry_pe_source",
)
POLICY = "tushare_proxy_then_tushare_then_akshare_cninfo_v1"


def positive(value):
    try:
        return not isinstance(value, bool) and isfinite(float(value)) and float(value) > 0
    except (ValueError, TypeError):
        return False


def visible_day(value, target):
    raw = str(value or "").replace("-", "")[:8]
    try:
        day = date(int(raw[:4]), int(raw[4:6]), int(raw[6:8]))
        return day.isoformat() if day <= target else None
    except (ValueError, TypeError):
        return None


def complete(data):
    from .tushare_dimension_router import has_data
    return all(has_data(data.get(key)) for key in FIELDS) and positive(data.get("industry_pe"))


def prepare_tushare_observation(data, target):
    """Keep PE and its classification/date as one indivisible observation."""
    data = dict(data)
    basis = dict(data.get("industry_valuation_basis") or {})
    day = visible_day(basis.get("data_date"), target)
    if not (positive(data.get("industry_pe")) and day and basis.get("industry_code")
            and basis.get("industry_name") and basis.get("classification_system") == "SW2021"):
        for key in INDUSTRY_OBSERVATION:
            data.pop(key, None)
        return data
    basis.update(data_date=day, scope="industry", statistic="provider_reported_pe",
                 profit_basis="not_specified_by_sw_daily_documentation")
    data["industry_valuation_basis"] = basis
    data["industry_valuation_date"] = day
    provenance = dict(data.get("_field_provenance") or {})
    provenance["industry_pe"] = {**(provenance.get("industry_pe") or {}), **basis}
    data["_field_provenance"] = provenance
    return data


def complete_cninfo(data, field_sources, *, ticker, target, trace):
    """Last resort: issuer-specific CSRC static weighted PE, never a market mean."""
    if positive(data.get("industry_pe")):
        return data, field_sources, False
    from .akshare_pit_context_adapter import AkSharePitContextAdapter
    from .uzi_request_timeout import remaining_request_budget, uzi_request_timeout_scope

    provider = "akshare_cninfo_valuation"
    attempt = {"source_id": "akshare_cninfo", "provider_id": provider,
               "field": "industry_pe", "as_of_date": target.isoformat()}
    try:
        remaining = remaining_request_budget()
        budget = min(10.0, remaining - .15) if remaining is not None else 10.0
        if budget <= 0:
            raise TimeoutError("valuation source budget exhausted")
        with uzi_request_timeout_scope(timeout_seconds=min(4.0, budget), total_timeout_seconds=budget):
            result = AkSharePitContextAdapter().get_company_cninfo_metrics(symbol=ticker, as_of_date=target)
        trace.extend(result.get("source_trace") or [])
        metrics = result.get("metrics") or {}
        source = result.get("field_source") or {}
        day = visible_day(metrics.get("data_date"), target)
        pe = metrics.get("industry_pe_weighted")
        if not (positive(pe) and day and metrics.get("industry_name_match")
                and "证监会" in str(source.get("classification_standard") or "")
                and str(source.get("symbol") or "").split(".")[0] == ticker.split(".")[0]):
            trace.append({**attempt, "status": "no_data", "reason": "no_valid_issuer_csrc_pe"})
            return data, field_sources, False
        basis = {"classification_system": "CSRC", "industry_code": source.get("classification_code"),
                 "industry_name": metrics["industry_name_match"], "data_date": day,
                 "scope": "industry", "statistic": "static_weighted_average", "profit_basis": "static",
                 "source_interface": "p_sysapi1087", "classification_source_interface": "p_stock2110",
                 "classification_method": "issuer_csrc_membership"}
        updated = {key: value for key, value in data.items() if key not in INDUSTRY_OBSERVATION}
        updated.update(industry_pe=float(pe), industry_valuation_date=day, industry_valuation_basis=basis)
        sources = {key: value for key, value in field_sources.items()
                   if key.split(".")[0] not in INDUSTRY_OBSERVATION}
        detail = {**source, **basis, "provider": provider, "origin": "direct",
                  "source_fields": ["静态市盈率-加权平均"]}
        sources["industry_pe"] = detail
        sources["industry_valuation_date"] = detail
        for key in basis:
            sources["industry_valuation_basis." + key] = detail
        trace.append({**attempt, "status": "available", "data_date": day,
                      "classification_system": "CSRC", "industry_name": basis["industry_name"]})
        return updated, sources, True
    except RESPONSE_ERRORS as exc:
        record_source_failure("cninfo.valuation", exc)
        trace.append({**attempt, "status": "provider_unavailable", "error_type": type(exc).__name__})
        return data, field_sources, False
