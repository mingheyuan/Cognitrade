"""One inventory meaning at the shared live/historical UZI source boundary.

The user-selected meaning is registered warehouse-receipt inventory. Preserve
the larger warehouse subtotal separately; never substitute it for receipts.
"""
from __future__ import annotations

from copy import deepcopy
from datetime import date, datetime, timedelta
import math
from zoneinfo import ZoneInfo

POLICY_VERSION = "registered-warehouse-inventory-v2"
BASIS = "registered_warehouse_receipt_inventory"
LABEL = "仓单对应库存"


def _number(value):
    if isinstance(value, bool):
        return None
    try:
        result = float(value)
        return result if math.isfinite(result) and result >= 0 else None
    except (TypeError, ValueError):
        return None


def _day(value):
    raw = str(value or "").strip()[:10]
    if len(raw) == 8 and raw.isdigit():
        raw = f"{raw[:4]}-{raw[4:6]}-{raw[6:]}"
    try:
        return date.fromisoformat(raw)
    except ValueError:
        return None


def _product(value):
    return str(value or "").strip().upper().split(".")[0].removesuffix("0")


def _reported_inventory(detail, contract, target):
    # Recognition comes from the requested interface and original table columns,
    # never from a generic numeric `stock` field or a translated display label.
    interface = detail.get("source_interface")
    if interface not in {"fut_inv_weekly", "99qh.warehouseTrend"}:
        return None, "inventory_scope_unverified"
    if detail.get("exchange") != "SHFE":
        return None, "inventory_exchange_unverified"
    if not contract or _product(detail.get("ts_code")) != contract:
        return None, "inventory_contract_mismatch"
    observed = _day(detail.get("trade_date"))
    if not observed or not target-timedelta(days=45) <= observed <= target:
        return None, "inventory_date_out_of_window"
    records = detail.get("records")
    if not isinstance(records, list) or not records:
        return None, "inventory_original_table_missing"
    if interface == "99qh.warehouseTrend":
        if detail.get("source_schema") != "99qh-public-warehouseTrend-v1":
            return None, "inventory_scope_unverified"
        if any(not isinstance(row, dict) or _day(row.get("date")) != observed for row in records):
            return None, "inventory_table_scope_mismatch"
        quantities = {_number(row.get("total")) for row in records}
        if len(quantities) != 1 or None in quantities:
            return None, "no_unambiguous_reported_grand_total"
        unit = detail.get("unit")
        expected = "千克" if contract in {"AU", "AG"} else "吨"
        if unit != expected:
            return None, "reported_total_or_unit_invalid"
        return {"quantity": quantities.pop(), "unit": unit, "subtotal": None,
                "observed_date": observed.isoformat()}, None
    if any(not isinstance(row, dict)
           or _product(row.get("ts_code")) != contract
           or str(row.get("exchange") or "").upper() not in {"SHFE", "SHF"}
           or _day(row.get("trade_date")) != observed for row in records):
        return None, "inventory_table_scope_mismatch"
    totals = []
    for row in records:
        if row.get("warehouse") == "总计" and row not in totals:
            totals.append(row)
    if len(totals) != 1:
        return None, "no_unambiguous_reported_grand_total"
    row = totals[0]
    subtotal = _number(row.get("cur_total"))
    unit = str(row.get("unit") or "").strip()
    expected = "千克" if contract in {"AU", "AG"} else "吨"
    if unit != expected:
        return None, "reported_total_or_unit_invalid"
    registered = _number(row.get("cur_futures"))
    if registered is None:
        return None, "registered_inventory_missing_or_invalid"
    if subtotal is not None and registered > subtotal:
        return None, "registered_inventory_exceeds_or_invalid_subtotal"
    return {"quantity": registered, "unit": unit, "subtotal": subtotal,
            "observed_date": observed.isoformat()}, None


def normalize_futures_inventory_result(result, *, as_of_date=None):
    """Rebuild inventory from coherent original registered-inventory evidence.

    Run after provider merging as well: a lower source cannot fill inventory
    with a warehouse subtotal, another contract, or an undated value. Never change prices
    or select another contract simply to obtain inventory.
    """
    if not isinstance(result, dict) or not isinstance(result.get("data"), dict):
        return result
    original = result["data"]
    if not set(original).intersection({"linked_contract", "contract_code", "inventory", "inventory_detail"}):
        return result
    target = as_of_date or datetime.now(ZoneInfo("Asia/Shanghai")).date()
    updated = deepcopy(result)
    data = updated["data"]
    policy = {"version": POLICY_VERSION, "basis": BASIS, "label": LABEL,
              "scope": "selected_commodity_exchange_delivery_warehouses_not_company_or_social_inventory",
              "excludes": "unregistered_goods_warehouse_subtotal_company_and_social_inventory",
              "source_priority": ["tushare_proxy", "tushare", "99qh"],
              "as_of_date": target.isoformat(), "max_observation_age_days": 45}
    detail = data.get("inventory_detail")
    detail = detail if isinstance(detail, dict) else {}
    contract = _product(data.get("contract_code") or data.get("ts_code"))
    measured, reason = _reported_inventory(detail, contract, target)
    if data.get("ts_code") and _product(data["ts_code"]) != contract:
        measured, reason = None, "inventory_contract_mismatch"
    sources = updated.get("field_sources")
    sources = sources if isinstance(sources, dict) else {}
    for field, method, fields in (
        ("linked_contract", "uzi_material_contract_selection", ["8_materials.materials_detail[].name", "8_materials.materials_detail[].code", "industry_material_mapping"]),
        ("price_trend", "first_last_close_pct", ["selected_contract_daily_close", "trade_date"]),
    ):
        if data.get(field) not in (None, "", "—"):
            prior = sources.get(field)
            entry = dict(prior) if isinstance(prior, dict) else {"provider": str(prior or result.get("source") or "uzi.material_mapping")}
            sources[field] = {**entry, "origin": "derived", "method": method, "source_fields": fields}
    inventory_source = sources.get("inventory")
    for path in list(sources):
        if path == "inventory" or path.startswith("inventory."):
            del sources[path]
    data["inventory_policy"] = policy
    if measured:
        quantity, unit = measured["quantity"], measured["unit"]
        data["inventory"] = f"{measured['observed_date']} 上期所仓单对应库存 {quantity:g}{unit}"
        data["inventory_detail"] = {**detail, "quantity": quantity, "unit": unit,
            "inventory_basis": BASIS, "inventory_label": LABEL,
            "inventory_subtotal": measured["subtotal"]}
        data["inventory_detail"].pop("total", None)
        data["inventory_detail"].pop("registered_inventory", None)
        data["inventory_detail"].pop("missing_reason", None)
        data["inventory_status"] = {"status": "observed", "basis": BASIS,
            "observed_date": measured["observed_date"]}
        prior = inventory_source if isinstance(inventory_source, dict) else {}
        provider = detail.get("provider") or prior.get("provider") or str(inventory_source or result.get("source") or "unknown")
        interface = detail["source_interface"]
        source_fields = ["cur_futures", "unit", "trade_date", "warehouse"] if interface == "fut_inv_weekly" else ["list3Data.list.total", "list3Data.list.date", "product.stockUnit"]
        sources["inventory"] = {**prior, "provider": provider, "origin": "direct",
            "source_interface": interface, "source_fields": source_fields,
            "observed_date": measured["observed_date"], "inventory_basis": BASIS,
            "coverage_scope": policy["scope"], "policy_version": POLICY_VERSION}
        for key in ("source_url", "response_sha256"):
            if detail.get(key):
                sources["inventory"][key] = detail[key]
        data.pop("inventory_rejected_observation", None)
    else:
        value = data.pop("inventory", None)
        if value not in (None, "", "—"):
            # Keep the rejected display value for diagnosis; it is not a
            # business field and must not count towards inventory coverage.
            data["inventory_rejected_observation"] = {"reported_value": value,
                "reason": reason, "used_for_inventory": False}
        data["inventory_status"] = {"status": "missing", "basis": BASIS,
            "reason": reason if detail or value or data.get("inventory_rejected_observation") else "no_verified_registered_inventory"}
        if detail:
            # A subtotal cached by another source cannot survive rejection.
            detail.pop("total", None)
            detail.pop("registered_inventory", None)
            detail.pop("quantity", None)
            detail.pop("inventory_subtotal", None)
            detail["missing_reason"] = reason
    if sources or "field_sources" in updated:
        updated["field_sources"] = sources
    return result if updated == result else updated
