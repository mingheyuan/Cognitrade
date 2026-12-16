"""99qh registered-inventory fallback at the common UZI source boundary."""
from __future__ import annotations

from copy import deepcopy
from datetime import datetime, timedelta
import hashlib
import json
import time
from zoneinfo import ZoneInfo

from research_system.common.records import parse_record_field, parse_section
from research_system.adapters.vendors.provider_execution import RESPONSE_ERRORS, record_source_failure
from bs4 import ParserRejectedMarkup

from .uzi_inventory_policy import POLICY_VERSION, parse_inventory_day, inventory_product, normalize_futures_inventory_result

# Public product IDs; the returned product code, exchange and unit are checked
# again. An ID alone never proves the commodity or measurement scope.
_PRODUCT_IDS = {"CU": 1, "AL": 3, "ZN": 4, "PB": 5, "NI": 6, "SN": 7,
                "AU": 9, "AG": 10, "RB": 11, "BU": 18}


def parse_99qh_receipts(html, *, product, target, source_url):
    from bs4 import BeautifulSoup
    soup = BeautifulSoup(html, "html.parser")
    visible = soup.get_text(" ", strip=True)
    if "仓单走势" not in visible or "仓单数量" not in visible:
        raise ValueError("99qh warehouse-receipt table labels missing")
    node = soup.find("script", id="__NEXT_DATA__")
    data = json.loads(node.string if node else "null")["props"]["pageProps"]["data"]
    metadata = data["product"]
    expected_unit = "千克" if product in {"AU", "AG"} else "吨"
    if (inventory_product(metadata.get("code")) != product
        or metadata.get("qhExchangeName") != "上海期货交易所"
        or metadata.get("stockUnit") != expected_unit):
        raise ValueError("99qh product or unit mismatch")
    records = [row for row in data.get("list3Data", {}).get("list", []) if isinstance(row, dict)]
    # The chart's public dated series reaches beyond the first 20 visible rows.
    records += [{"date": row[0], "total": row[1], "change": row[2]}
                for row in data.get("list1Data", {}).get("list", [])
                if isinstance(row, list) and len(row) >= 3]
    records = [row for row in records if parse_inventory_day(row.get("date"))
               and target-timedelta(days=45) <= parse_inventory_day(row["date"]) <= target]
    if not records:
        return None
    latest = max(parse_inventory_day(row["date"]) for row in records)
    rows = []
    for row in records:
        if parse_inventory_day(row["date"]) == latest:
            selected = {"date": latest.isoformat(), "total": row.get("total"), "change": row.get("change")}
            if selected not in rows:
                rows.append(selected)
    return {"trade_date": latest.isoformat(), "ts_code": product, "exchange": "SHFE",
        "unit": expected_unit, "records": rows, "provider": "99qh.inventory",
        "source_interface": "99qh.warehouseTrend", "source_schema": "99qh-public-warehouseTrend-v1",
        "source_url": source_url, "response_sha256": hashlib.sha256(html.encode()).hexdigest(),
        "frequency": "daily", "selection": "latest_dated_observation_at_or_before_target",
        "source_unit_field": "product.stockUnit"}


def collect_99qh_receipts(product, target, *, deadline):
    import requests
    product_id = _PRODUCT_IDS.get(product)
    if product_id is None:
        return None, {"source_id": "99qh", "provider_id": "99qh.inventory", "status": "not_supported",
                      "reason": "warehouse_receipt_unit_not_verified_for_product"}
    url = f"https://www.99qh.com/data/warehouseTrend?productId={product_id}"
    remaining = deadline-time.monotonic()
    if remaining <= 0:
        raise TimeoutError("inventory fallback deadline exceeded")
    with requests.get(url, timeout=min(6.0, remaining), allow_redirects=False, stream=True) as response:
        if response.status_code != 200:
            raise ValueError("99qh public page HTTP failure")
        body = bytearray()
        for chunk in response.iter_content(65536):
            if time.monotonic() >= deadline:
                raise TimeoutError("inventory fallback deadline exceeded")
            body.extend(chunk)
            if len(body) > 6*1024*1024:
                raise ValueError("99qh public page exceeds limit")
    detail = parse_99qh_receipts(body.decode("utf-8"), product=product, target=target, source_url=url)
    return detail, {"source_id": "99qh", "provider_id": "99qh.inventory",
        "status": "available" if detail else "no_data", "source_interface": "99qh.warehouseTrend",
        "request_executed": True, "bounded_query_completed": True, "source_url": url,
        "query_window": {"start": (target-timedelta(days=45)).isoformat(), "end": target.isoformat()},
        "observed_date": detail["trade_date"] if detail else None}


def complete_futures_inventory_result(result, *, as_of_date=None, deadline=None, collect=None):
    result = normalize_futures_inventory_result(result, as_of_date=as_of_date)
    data = parse_record_field(result, "data")
    if data is None:
        return result
    contract = inventory_product(data.get("contract_code") or data.get("ts_code"))
    if not contract or parse_section(data.get("inventory_status")).get("status") == "observed":
        return result
    target = as_of_date or datetime.now(ZoneInfo("Asia/Shanghai")).date()
    marker = {"version": POLICY_VERSION, "as_of_date": target.isoformat(), "product": contract}
    if data.get("inventory_fallback_attempt") == marker:
        return result
    from .uzi_request_timeout import remaining_request_budget
    now = time.monotonic(); remaining = remaining_request_budget()
    end = min(deadline if deadline is not None else float("inf"), now+8,
              now+remaining-0.2 if remaining is not None else float("inf"))
    try:
        detail, attempt = (collect or collect_99qh_receipts)(contract, target, deadline=end)
    except (*RESPONSE_ERRORS, ParserRejectedMarkup) as exc:
        record_source_failure("inventory.receipts", exc)
        detail, attempt = None, {"source_id": "99qh", "provider_id": "99qh.inventory",
            "status": "timeout" if isinstance(exc, TimeoutError) else "provider_unavailable",
            "error_type": type(exc).__name__}
    updated = deepcopy(result)
    updated["data"]["inventory_fallback_attempt"] = marker
    updated["_source_trace"] = list(updated.get("_source_trace") or []) + [attempt]
    if detail:
        updated["data"]["inventory_detail"] = detail
        updated = normalize_futures_inventory_result(updated, as_of_date=target)
        if (updated["data"].get("inventory_status") or {}).get("status") != "observed":
            updated["_source_trace"][-1] = {**attempt, "status": "parse_failed",
                "reason": updated["data"]["inventory_status"]["reason"]}
    # This prevents a slow native price fallback after all three native fields
    # have already been acquired; metadata alone does not establish coverage.
    from ..tushare.observations import has_data
    if all(has_data(updated["data"].get(field)) for field in ("linked_contract", "price_trend", "inventory")):
        updated["_pipeline"] = {**(updated.get("_pipeline") or {}), "quality": "complete"}
    return updated
