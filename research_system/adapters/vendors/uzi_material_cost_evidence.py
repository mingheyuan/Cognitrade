"""Disclosed material cost share, shared by live and historical UZI lanes.

Prices and inventories cannot supply this ratio. Both numerator and denominator
must belong to the issuer's same report, period, currency and accounting scope.
"""
from __future__ import annotations

import hashlib
import re
import time
from collections import OrderedDict
from copy import deepcopy
from datetime import date, datetime, timedelta
from decimal import ROUND_HALF_UP, Decimal, DecimalException
from io import BytesIO
from threading import Lock
from urllib.parse import urlsplit
from zoneinfo import ZoneInfo

from pypdf.errors import DependencyError, PyPdfError

from research_system.adapters.tushare.queries import QUERY_ERRORS
from research_system.adapters.vendors.provider_execution import (
    RESPONSE_ERRORS,
    record_source_failure,
)
from research_system.common.numbers import parse_decimal_amount
from research_system.common.records import parse_record_field

_COST_SHARE_PARSE_CACHE_MAXSIZE = 256
_COST_SHARE_PARSE_CACHE_TTL_SECONDS = 3600.0
_COST_SHARE_PARSE_CACHE_LOCK = Lock()
_COST_SHARE_PARSE_CACHE: OrderedDict[tuple[str, str, str], dict] = OrderedDict()


def clear_cost_share_cache() -> None:
    """Clear the PIT-safe annual report cost-share parse cache."""
    with _COST_SHARE_PARSE_CACHE_LOCK:
        _COST_SHARE_PARSE_CACHE.clear()

POLICY_VERSION = "material-cost-disclosure-v1"
_MONEY = r"((?:\d{1,3}(?:,\d{3})+|\d+)\s*\.\s*\d{2})(?!\d|%)"
_ROW = re.compile(r"(?:材料费|直接材料|原材料)\s+" + _MONEY + r"\s+(\d+(?:\.\d+)?)%")


def parse_cost_table(pages, *, year):
    """Accept company-wide cost shares only, never segment costs as materials.

Native PDF extraction wraps monetary decimals onto a new line. Read rows only
inside the labelled cost composition table and its explicitly dated first
column. Ambiguous multi-table/industry-and-product breakdowns remain missing.
"""
    joined = "\n".join(text for _, text in pages)
    heading = re.search(r"营业\s*成本\s*构成", joined)
    if not heading:
        return None
    block = joined[heading.end():]
    following = re.search(r"\n\s*(?:[（(]\d+[）)]|\d+[．.、])\s*[\u4e00-\u9fff]", block)
    if following:
        block = block[:following.start()]
    years = re.findall(r"(20\d{2})\s*年", block[:700])
    if (years and int(years[0]) != year) or (not years and not re.search(r"本报告期[\s\S]*上年同期", block[:700])):
        return None
    if not re.search(r"占\s*营业\s*成本\s*比\s*重", block):
        return None
    unit = re.search(r"单位\s*[:：]\s*(亿元|万元|元)", joined[max(0, heading.start()-120):heading.end()+450])
    if not unit:
        return None
    scale = {"元": Decimal(1), "万元": Decimal(10000), "亿元": Decimal(100000000)}[unit.group(1)]
    rows = [{"amount_cny": parse_decimal_amount(amount)*scale, "printed_share_pct": parse_decimal_amount(share)}
            for amount, share in _ROW.findall(block)]
    if not rows or any(row["amount_cny"] < 0 or not 0 <= row["printed_share_pct"] <= 100 for row in rows):
        return None
    # Two different presentations cannot be summed into one material numerator.
    if "产品分类" in block and "行业分类" in block:
        return None
    if sum(row["printed_share_pct"] for row in rows) > 100:
        return None
    totals = [parse_decimal_amount(x)*scale for x in re.findall(r"(?:总计|合计)\s+" + _MONEY, block)]
    subtotals = [parse_decimal_amount(x)*scale for x in re.findall(r"小计\s+" + _MONEY, block)]
    other = [parse_decimal_amount(x)*scale for x in re.findall(r"其他业务成本\s+" + _MONEY, block)]
    if len(totals) == 1:
        denominator = totals[0]
    elif subtotals:
        denominator = sum(subtotals + other)
    else:
        denominator = None
    return {"rows": rows, "material_cost_cny": sum(row["amount_cny"] for row in rows),
            "pdf_operating_cost_cny": denominator, "excerpt": block.strip()[:6000],
            "pages": [index for index, text in pages if re.search(r"营业\s*成本\s*构成|材料费|直接材料", text)]}


def _eligible_document(row, code, target):
    title = str(row.get("title") or "")
    report = re.search(r"(20\d{2})\s*年?\s*(半年度|年度)报告", title)
    if not report or any(word in title for word in ("摘要", "英文", "审计报告", "董事会")):
        return None
    if str(row.get("security_code") or row.get("ts_code") or "").split(".")[0] != code:
        return None
    parsed = urlsplit(str(row.get("url") or ""))
    path = re.fullmatch(r"/finalpage/(20\d{2}-\d{2}-\d{2})/(\d+)\.[Pp][Dd][Ff]", parsed.path)
    if parsed.scheme not in ("https", "http") or parsed.hostname != "static.cninfo.com.cn" or not path or parsed.query or parsed.fragment:
        return None
    try:
        published = date.fromisoformat(str(row.get("published_at"))[:10])
        attachment_date = date.fromisoformat(path.group(1))
        year = int(report.group(1)); half = report.group(2) == "半年度"
        period_end = date(year, 6, 30) if half else date(year, 12, 31)
    except (ValueError, TypeError) as exc:
        record_source_failure("materials.report_date", exc)
        return None
    if published != attachment_date or not period_end <= published <= target:
        return None
    if row.get("announcement_id") and str(row["announcement_id"]) != path.group(2):
        return None
    return {**row, "url": "https://static.cninfo.com.cn" + parsed.path,
            "published_at": published.isoformat(), "report_year": year,
            "period_start": date(year, 1, 1).isoformat(), "period_end": period_end.isoformat(),
            "period_label": f"{year}年上半年" if half else f"{year}年度"}


def _clients(settings, deadline, trace):
    from .tushare_client import create_tushare_client
    for source, token, endpoint in (("tushare_proxy", settings.tushare_proxy_token, settings.tushare_proxy_url),
                                     ("tushare", settings.tushare_token, None)):
        if token and deadline > time.monotonic():
            try:
                yield source, create_tushare_client(token, endpoint=endpoint,
                    timeout=min(6, deadline-time.monotonic()), source_id=source)
            except QUERY_ERRORS as exc:
                record_source_failure("materials.client", exc)
                trace.append({"provider_id": source, "status": "provider_unavailable",
                              "error_type": type(exc).__name__})


def _query(client, source, api, trace, deadline, *, fields, **params):
    remaining = deadline-time.monotonic()
    if remaining <= 0:
        return []
    try:
        client.set_timeout(min(6, remaining))
        frame = client.query(api, fields=fields, **params)
        rows = frame.to_dict("records") if frame is not None else []
        trace.append({"provider_id": source + "." + api, "source_id": source, "interface": api,
                      "status": "available" if rows else "no_data", "count": len(rows), "params": params})
        return rows
    except (*QUERY_ERRORS, AttributeError) as exc:
        record_source_failure("materials.query", exc)
        trace.append({"provider_id": source + "." + api, "source_id": source, "interface": api,
                      "status": "provider_unavailable", "error_type": type(exc).__name__})
        return []


def _notice_documents(code, target, *, deadline):
    from .cninfo_notice_adapter import CninfoNoticeAdapter
    return CninfoNoticeAdapter().search_public_documents(
        query=f"{code} 年度报告", start_date=target-timedelta(days=730),
        end_date=target, deadline=deadline, page_size=50, max_pages=2)


def _read_document(row, *, deadline):
    import requests
    from pypdf import PdfReader
    remaining = deadline-time.monotonic()
    if remaining <= 0:
        raise TimeoutError("material cost deadline exhausted")
    with requests.get(row["url"], stream=True, timeout=min(6, remaining), allow_redirects=False) as response:
        response.raise_for_status()
        if response.status_code != 200:
            raise ValueError("unexpected material report response")
        chunks, size = [], 0
        for chunk in response.iter_content(65536):
            if time.monotonic() >= deadline:
                raise TimeoutError("material cost deadline exhausted")
            size += len(chunk)
            if size > 12*1024*1024:
                raise ValueError("material report byte limit")
            chunks.append(chunk)
    content = b"".join(chunks)
    if not content.startswith(b"%PDF"):
        raise ValueError("material report is not PDF")
    reader = PdfReader(BytesIO(content), strict=False)
    pages = []
    for i, page in enumerate(reader.pages[:100]):
        if time.monotonic() >= deadline:
            raise TimeoutError("material cost deadline exhausted")
        pages.append((i+1, page.extract_text() or ""))
    issuer = str(row.get("issuer") or row.get("name") or row["title"].split("：")[0]).strip()
    if not issuer or issuer not in re.sub(r"\s+", "", "\n".join(x[1] for x in pages[:3])):
        raise ValueError("material report issuer mismatch")
    return pages, {"document_sha256": hashlib.sha256(content).hexdigest(), "document_bytes": size,
                   "document_pages_total": len(reader.pages), "document_pages_read": len(pages),
                   "document_text_truncated": len(pages) < len(reader.pages)}


def collect_cost_share(symbol, target, *, settings, deadline, notice_search=None, read=None):
    """Return a bounded disclosure calculation, preserving every failed source."""
    code = str(symbol).split(".")[0]
    if not re.fullmatch(r"\d{6}", code) or str(symbol).upper().endswith((".HK", ".US")):
        return None, [], [{"provider_id": POLICY_VERSION, "status": "not_supported"}]
    symbol = code + (".SH" if code.startswith(("6", "9")) else ".SZ")
    trace, documents = [], []
    clients = list(_clients(settings, deadline, trace))
    for source, client in clients:
        rows = _query(client, source, "anns_d", trace, deadline,
            fields="ts_code,ann_date,rec_time,name,title,url", ts_code=symbol,
            start_date=(target-timedelta(days=730)).strftime("%Y%m%d"), end_date=target.strftime("%Y%m%d"))
        for row in rows:
            # rec_time is an additional publication bound, not the report period.
            stamp = str(row.get("rec_time") or "").strip()
            if stamp and stamp not in ("NaT", "nan", "None"):
                try:
                    if datetime.fromisoformat(stamp).date() > target:
                        continue
                except ValueError as exc:
                    record_source_failure("materials.publication_date", exc)
                    continue
            ann = str(row.get("ann_date") or "")
            if re.fullmatch(r"\d{8}", ann):
                ann = f"{ann[:4]}-{ann[4:6]}-{ann[6:]}"
            if doc := _eligible_document({**row, "published_at": ann, "provider_id": source + ".anns_d"}, code, target):
                documents.append(doc)
        if documents:
            break
    def document_candidates():
        # TuShare discovery has priority. If its PDFs provide no usable table,
        # continue through the publisher's existing source instead of stopping.
        tried = set()
        for lower in (False, True):
            candidates = documents
            if lower:
                if time.monotonic() >= deadline:
                    return
                found = (notice_search or _notice_documents)(code, target, deadline=deadline)
                trace.extend(found.get("source_trace") or [])
                candidates = [doc for item in found.get("results") or []
                              if (doc := _eligible_document(item, code, target))]
            ordered = sorted({row["url"]: row for row in candidates}.values(),
                             key=lambda row: (row["period_end"], row["published_at"]), reverse=True)
            for item in [row for row in ordered if row["url"] not in tried][:3]:
                tried.add(item["url"])
                yield item
    evidence = []
    for row in document_candidates():
        if time.monotonic() >= deadline:
            break
        try:
            cache_key = None
            table = None
            receipt = None
            use_parse_cache = (
                (read is None or read is _read_document)
                and bool(row.get("published_at"))
                and bool(row.get("url"))
            )
            if use_parse_cache:
                cache_key = (symbol, str(row["published_at"]), str(row["url"]))
                with _COST_SHARE_PARSE_CACHE_LOCK:
                    cached = _COST_SHARE_PARSE_CACHE.get(cache_key)
                    if cached is not None:
                        if time.monotonic() - cached["created_at"] <= _COST_SHARE_PARSE_CACHE_TTL_SECONDS:
                            _COST_SHARE_PARSE_CACHE.move_to_end(cache_key)
                            table = deepcopy(cached["table"])
                            receipt = deepcopy(cached["receipt"])
                        else:
                            del _COST_SHARE_PARSE_CACHE[cache_key]
            if receipt is None:
                pages, receipt = (read or _read_document)(row, deadline=deadline)
                table = parse_cost_table(pages, year=row["report_year"])
                if use_parse_cache and cache_key is not None:
                    with _COST_SHARE_PARSE_CACHE_LOCK:
                        _COST_SHARE_PARSE_CACHE[cache_key] = {
                            "created_at": time.monotonic(),
                            "table": deepcopy(table),
                            "receipt": deepcopy(receipt),
                        }
                        _COST_SHARE_PARSE_CACHE.move_to_end(cache_key)
                        while len(_COST_SHARE_PARSE_CACHE) > _COST_SHARE_PARSE_CACHE_MAXSIZE:
                            _COST_SHARE_PARSE_CACHE.popitem(last=False)
            if not table:
                trace.append({"provider_id": "cninfo.material_cost_table", "status": "no_usable_cost_table",
                              "url": row["url"], "period_end": row["period_end"], **receipt})
                continue
            denominator, denominator_source = None, None
            for source, client in clients:
                rows = _query(client, source, "income", trace, deadline,
                    fields="ts_code,ann_date,f_ann_date,end_date,report_type,oper_cost", ts_code=symbol,
                    period=row["period_end"].replace("-", ""), report_type="1")
                valid = [item for item in rows if item.get("ts_code") == symbol
                         and str(item.get("end_date")) == row["period_end"].replace("-", "")
                         and str(item.get("report_type")) == "1"
                         and re.fullmatch(r"\d{8}", str(item.get("ann_date") or ""))
                         and str(item["ann_date"]) <= target.strftime("%Y%m%d")
                         and (not item.get("f_ann_date") or str(item["f_ann_date"]) <= target.strftime("%Y%m%d"))]
                values = {parse_decimal_amount(item.get("oper_cost")) for item in valid}
                values.discard(None)
                pdf_total = table["pdf_operating_cost_cny"]
                if len(values) == 1:
                    candidate = values.pop()
                    if pdf_total is not None and abs(candidate-pdf_total) > Decimal("0.02"):
                        trace.append({"provider_id": source + ".income", "status": "scope_or_version_mismatch"})
                        continue
                    denominator, denominator_source = candidate, source + ".income"
                    break
            if denominator is None:
                denominator, denominator_source = table["pdf_operating_cost_cny"], "cninfo.cost_table_subtotals"
            if denominator is None or denominator <= 0 or table["material_cost_cny"] > denominator:
                raise ValueError("material cost denominator missing or invalid")
            if any(abs(item["amount_cny"]/denominator*100-item["printed_share_pct"]) > Decimal("0.02") for item in table["rows"]):
                raise ValueError("material costs are not company-wide shares")
            ratio = table["material_cost_cny"]/denominator*100
            value = str(ratio.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP))
            item = {"title": row["title"], "url": row["url"], "published_at": row["published_at"],
                    "security_code": code, "period_start": row["period_start"], "period_end": row["period_end"],
                    "period_label": row["period_label"], "source_interface": row["provider_id"],
                    "catalog_receipt_sha256": row.get("catalog_receipt_sha256"),
                    "document_pages": table["pages"], "excerpt": table["excerpt"], **receipt}
            evidence.append(item)
            details = {"value_pct": float(value), "material_cost_cny": str(table["material_cost_cny"]),
                       "operating_cost_cny": str(denominator), "currency": "CNY",
                       "scope": "consolidated_company_operating_cost", "numerator_label": "材料费",
                       "method": "sum_disclosed_material_cost_divided_by_same_period_operating_cost",
                       "denominator_source": denominator_source,
                       "disclosed_material_rows": [{k: str(v) for k, v in item.items()} for item in table["rows"]],
                       **{key: item[key] for key in ("published_at", "period_start", "period_end", "url", "document_sha256", "document_pages")}}
            trace.append({"provider_id": "cninfo.material_cost_table", "status": "available",
                          "period_end": row["period_end"], "url": row["url"]})
            return {"cost_share": f"材料费占营业成本约{value}%（{row['period_label']}）",
                    "cost_share_details": details}, evidence, trace
        except (*RESPONSE_ERRORS, DecimalException, PyPdfError, DependencyError) as exc:
            record_source_failure("materials.table", exc)
            trace.append({"provider_id": "cninfo.material_cost_table", "status": "provider_unavailable",
                          "url": row["url"], "error_type": type(exc).__name__})
    return None, evidence, trace


def complete_materials_result(result, symbol, *, as_of_date=None, settings=None, deadline=None, collect=None):
    data = parse_record_field(result, "data")
    if data is None:
        return result
    if not any(field in data for field in ("core_material", "materials_detail", "cost_share")):
        return result
    target = as_of_date or datetime.now(ZoneInfo("Asia/Shanghai")).date()
    marker = {"version": POLICY_VERSION, "as_of_date": target.isoformat()}
    if data.get("material_cost_evidence_policy") == marker:
        return result
    if settings is None:
        from research_system.configuration import Settings
        settings = Settings.from_env()
    from .uzi_request_timeout import remaining_request_budget
    remaining = remaining_request_budget(); now = time.monotonic()
    end = min(deadline if deadline is not None else float("inf"), now+36,
              now+remaining-0.2 if remaining is not None else float("inf"))
    try:
        if end <= now:
            acquired, documents, trace = None, [], [{"provider_id": POLICY_VERSION,
                "status": "timeout", "reason": "request_deadline_exhausted"}]
        else:
            acquired, documents, trace = (collect or collect_cost_share)(symbol, target, settings=settings, deadline=end)
    except (*RESPONSE_ERRORS, DecimalException) as exc:
        record_source_failure("materials.evidence", exc)
        acquired, documents, trace = None, [], [{"provider_id": POLICY_VERSION,
            "status": "provider_unavailable", "error_type": type(exc).__name__}]
    updated = deepcopy(result); data = updated["data"]
    data["material_cost_evidence_policy"] = marker
    data["material_cost_documents"] = documents
    updated["_source_trace"] = list(updated.get("_source_trace") or []) + trace
    if acquired:
        data.update(acquired)
        detail = acquired["cost_share_details"]
        updated.setdefault("field_sources", {})["cost_share"] = {
            "provider": "cninfo.material_cost_table", "origin": "derived", "hypothesis": False,
            "method": detail["method"], "source_interface": "financial_report_pdf",
            "source_fields": ["报告.营业成本构成.材料费", "income.oper_cost" if str(detail['denominator_source']).endswith('.income') else "报告.营业成本构成.营业成本合计"],
            **detail}
        data["material_cost_status"] = {"status": "evidenced", "period_end": detail["period_end"]}
    else:
        data["material_cost_status"] = {"status": "missing", "reason": "no_verified_material_cost_ratio"}
        if data.get("cost_share") == "原材料约占 25-40%":
            data["cost_share"] += "（原生估计，无披露证据）"
            updated.setdefault("field_sources", {})["cost_share"] = {
                "provider": "native_uzi_material_estimate", "origin": "derived", "hypothesis": True}
    return updated
