"""Shared PIT-safe CNINFO annual report PDF extractor for 14_moat and 5_chain.

Downloads each issuer's latest cutoff-visible full annual report once (in-process
cache keyed by report URL) and extracts:
1. 《核心竞争力分析》 section text for 14_moat.
2. “主要销售客户和主要供应商情况” top-5 client/supplier concentration for 5_chain.
"""
from __future__ import annotations

import fcntl
import hashlib
import json
import logging
import re
import threading
from datetime import date, datetime, timedelta
from io import BytesIO
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

import requests

from research_system.adapters.vendors.akshare_events_adapter import (
    _CNINFO_HEADERS,
    _CNINFO_QUERY_URL,
    AkShareEventsAdapter,
)
from research_system.adapters.vendors.disclosure_cache import (
    disclosure_cache_directory,
    publish_disclosure,
)
from research_system.common.numbers import parse_python_float

_LOGGER = logging.getLogger(__name__)
_CHINA_TZ = ZoneInfo("Asia/Shanghai")
_REPORT_CACHE_LOCK = threading.Lock()
_REPORT_CACHE: dict[str, dict[str, Any]] = {}


_ANNUAL_REPORT_PARSER_VERSION = 2


def _read_disk_report(cache_path: Path) -> dict[str, Any] | None:
    try:
        if cache_path.is_file():
            doc = json.loads(cache_path.read_text(encoding="utf-8"))
            if (isinstance(doc, dict) and doc.get("url") and "core_competitiveness" in doc
                    and int(doc.get("parser_version") or 1) >= _ANNUAL_REPORT_PARSER_VERSION):
                return doc
    except (OSError, ValueError, TypeError, OverflowError, RecursionError) as exc:
        # A corrupt entry cannot establish which parser version was used.
        _LOGGER.warning("cninfo.annual cache read failed type=%s", type(exc).__name__)
    return None


def _clean_number(raw: str) -> float | None:
    text = str(raw or "").replace(",", "").replace(" ", "").strip()
    return parse_python_float(text)


def _extract_core_competitiveness(pages: list[str]) -> dict[str, Any]:
    """Locate the body 《核心竞争力分析》 section (skipping TOC) and return text + page span."""
    start_idx: int | None = None
    for idx, txt in enumerate(pages):
        if "核心竞争力分析" not in txt:
            continue
        # Skip Table of Contents pages (contain leader dots like "......." or "目录")
        compact = re.sub(r"\s+", "", txt)
        if "目录" in compact[:60] or re.search(r"核心竞争力分析[\.·…]{3,}", compact):
            continue
        # Prefer actual numbered section heading (e.g. "三、核心竞争力分析" or "二、核心竞争力分析")
        if re.search(r"[一二三四五六七八九十\d]+[、\.．]\s*核心竞争力分析", txt):
            start_idx = idx
            break
        if start_idx is None:
            start_idx = idx

    if start_idx is None:
        return {"found": False, "text": "", "pages": []}

    collected: list[str] = []
    used_pages: list[int] = []
    # Collect from heading through up to 5 pages or until the next major section heading.
    next_section_re = re.compile(
        r"\n\s*(?:[三四五六七八九十]+[、\.．]\s*(?:主营业务分析|非主营业务分析|资产及负债状况|投资状况|公司未来发展)|第四节|第五节)"
    )
    for offset in range(6):
        p_idx = start_idx + offset
        if p_idx >= len(pages):
            break
        page_text = pages[p_idx] or ""
        if offset == 0:
            m_start = re.search(r"(?:[一二三四五六七八九十\d]+[、\.．]\s*)?核心竞争力分析", page_text)
            chunk = page_text[m_start.start():] if m_start else page_text
        else:
            chunk = page_text
        m_end = next_section_re.search(chunk)
        if m_end and (offset > 0 or m_end.start() > 40):
            chunk = chunk[:m_end.start()]
            if chunk.strip():
                collected.append(chunk.strip())
                used_pages.append(p_idx + 1)
            break
        if chunk.strip():
            collected.append(chunk.strip())
            used_pages.append(p_idx + 1)

    full_text = "\n".join(collected).strip()
    return {"found": bool(full_text), "text": full_text, "pages": used_pages}


def _extract_client_concentration(pages: list[str]) -> dict[str, Any] | None:
    """Parse CSRC/SZSE/SSE/STAR annual report disclosures for top-5 customer concentration."""
    for idx, txt in enumerate(pages):
        if ("前五名客户" not in txt and "前五大客户" not in txt) or ("%" not in txt and "比例" not in txt):
            continue
        # Combine with next page in case the table or paragraph crosses a page break.
        combined = txt + ("\n" + pages[idx + 1] if idx + 1 < len(pages) else "")
        compact = re.sub(r"\s+", "", combined)

        top5_pct: float | None = None
        top1_from_prose: float | None = None

        # Pattern 1: SZSE standard table
        m_pct = re.search(
            r"前五名客户合计销售金额占年度销售总额比例[^\d]{0,20}(\d+(?:\.\d+)?)\s*%",
            combined,
        )
        if m_pct:
            top5_pct = _clean_number(m_pct.group(1))

        # Pattern 2: Dual-listed / SMIC phrasing ("第一名和前五名客户销售额分别占年度主营业务收入的 8.0%和 35.8%")
        if top5_pct is None:
            m_dual = re.search(
                r"第一名(?:客户)?(?:和|与|及)前五名客户销售(?:额|金额)分别占(?:年度)?(?:主营业务收入|营业收入|销售总额)的?(\d+(?:\.\d+)?)%(?:和|与|、)(\d+(?:\.\d+)?)%",
                compact,
            )
            if m_dual:
                top1_from_prose = _clean_number(m_dual.group(1))
                top5_pct = _clean_number(m_dual.group(2))

        # Pattern 3: SSE / STAR Market standard phrasing ("前五名客户销售额 305,412.50 万元，占年度销售总额 48.21%")
        if top5_pct is None:
            m_sse = re.search(
                r"前五[名大]客户销售(?:额|金额)[^。；;\n]{0,60}?占(?:年度)?(?:销售总额|营业收入|主营业务收入)(?:比例)?(?:为|的)?[^\d]{0,10}(\d+(?:\.\d+)?)\s*%",
                compact,
            )
            if m_sse:
                top5_pct = _clean_number(m_sse.group(1))

        # Pattern 4: Generic fallback ("前五大客户 ... 合计 ... xx%")
        if top5_pct is None:
            m_gen = re.search(
                r"前五[名大]客户.{0,40}?合计.{0,40}?(\d+(?:\.\d+)?)\s*%",
                combined,
                flags=re.S,
            )
            if m_gen:
                top5_pct = _clean_number(m_gen.group(1))

        if top5_pct is None or not (0.0 <= top5_pct <= 100.0):
            continue

        top5_amt: float | None = None
        m_amt_yuan = re.search(
            r"前五名客户合计销售金额（元）[^\d]{0,15}([\d,]+(?:\.\d+)?)",
            combined,
        )
        if m_amt_yuan:
            top5_amt = _clean_number(m_amt_yuan.group(1))
        else:
            m_amt_unit = re.search(
                r"前五[名大]客户销售(?:额|金额)(?:为|合计)?([\d,]+(?:\.\d+)?)(亿元|万元|元)",
                compact,
            )
            if m_amt_unit:
                base_val = _clean_number(m_amt_unit.group(1))
                unit = m_amt_unit.group(2)
                if base_val is not None:
                    factor = 1e8 if unit == "亿元" else 1e4 if unit == "万元" else 1.0
                    top5_amt = base_val * factor

        related_pct: float | None = None
        m_rel = re.search(
            r"前五[名大]客户销售(?:额|金额)中关联方销售(?:额|金额)[^。；;\n]{0,40}?占(?:年度)?(?:销售总额|营业收入|主营业务收入)(?:比例)?[^\d]{0,10}(\d+(?:\.\d+)?)\s*%",
            compact,
        )
        if m_rel:
            related_pct = _clean_number(m_rel.group(1))
        elif re.search(r"前五[名大]客户[^。；;\n]{0,25}(?:中无关联方|不存在关联方|均非关联方)", compact):
            related_pct = 0.0

        m_sup = re.search(
            r"前五[名大]供应商(?:合计)?采购(?:额|金额)[^。；;\n]{0,40}?占(?:年度)?采购总额(?:比例)?[^\d]{0,10}(\d+(?:\.\d+)?)\s*%",
            compact,
        )
        top5_sup_pct = _clean_number(m_sup.group(1)) if m_sup else None

        # Extract individual top-5 client rows if present in standard table layout.
        clients: list[dict[str, Any]] = []
        client_block_match = re.search(
            r"公司前\s*5\s*大客户资料(.{0,1200}?)(?:合计|主要客户其他情况|公司主要供应商)",
            combined,
            flags=re.S,
        )
        if client_block_match:
            block = client_block_match.group(1)
            for row_m in re.finditer(
                r"(?:^|\n)\s*([1-5])\s+([^\n\d][^\n]{0,40}?)\s+([\d,]+(?:\.\d+)?)\s+(\d+(?:\.\d+)?)\s*%",
                block,
            ):
                rank = int(row_m.group(1))
                cname = row_m.group(2).strip()
                amt = _clean_number(row_m.group(3))
                pct = _clean_number(row_m.group(4))
                if pct is not None:
                    clients.append({
                        "rank": rank,
                        "name": cname,
                        "sales_amount_yuan": amt,
                        "sales_ratio_pct": pct,
                    })

        top1_pct = clients[0]["sales_ratio_pct"] if clients else top1_from_prose
        return {
            "top5_sales_ratio_pct": top5_pct,
            "top5_sales_amount_yuan": top5_amt,
            "related_party_sales_ratio_pct": related_pct,
            "top1_sales_ratio_pct": top1_pct,
            "top5_clients": clients,
            "top5_suppliers_ratio_pct": top5_sup_pct,
            "page": idx + 1,
        }
    return None


def parse_annual_report_pages(
    pages: list[str], *, title: str, published_at: str, url: str
) -> dict[str, Any]:
    year_m = re.search(r"(20\d{2})年年度报告", title)
    report_year = int(year_m.group(1)) if year_m else None
    core = _extract_core_competitiveness(pages)
    client = _extract_client_concentration(pages)
    return {
        "title": title,
        "report_year": report_year,
        "published_at": published_at,
        "url": url,
        "page_count": len(pages),
        "core_competitiveness": core,
        "client_concentration": client,
    }


def fetch_latest_annual_report(
    symbol: str, *, as_of_date: date | None = None, timeout: float = 25.0
) -> dict[str, Any] | None:
    """Fetch and parse the latest PIT-visible full annual report from CNINFO."""
    raw = str(symbol or "").strip().upper()
    match = re.search(r"(\d{6})", raw)
    if not match:
        return None
    code = match.group(1)
    if code.startswith(("000", "001", "002", "003", "3")):
        column = "szse"
    elif code.startswith(("600", "601", "603", "605", "688", "689")):
        column = "sse"
    else:
        column = "bse"

    target = as_of_date or datetime.now(_CHINA_TZ).date()
    start = target - timedelta(days=730)

    session = requests.Session()
    try:
        org_id = AkShareEventsAdapter()._lookup_org_id(code, session)
        resp = session.post(
            _CNINFO_QUERY_URL,
            data={
                "pageNum": 1,
                "pageSize": 30,
                "column": column,
                "tabName": "fulltext",
                "plate": "",
                "stock": f"{code},{org_id}",
                "searchkey": "年度报告",
                "secid": "",
                "category": "",
                "trade": "",
                "seDate": f"{start.isoformat()}~{target.isoformat()}",
                "sortName": "",
                "sortType": "",
                "isHLtitle": "false",
            },
            headers=_CNINFO_HEADERS,
            timeout=min(15.0, timeout),
            allow_redirects=False,
        )
        resp.raise_for_status()
        anns = (resp.json() or {}).get("announcements") or []

        candidates = []
        exclude_terms = ("摘要", "英文", "更正", "修订", "社会责任", "可持续发展", "ESG", "审计", "半年度", "制度", "提示", "回复", "问询")
        for item in anns:
            if str(item.get("secCode") or "").strip() != code:
                continue
            title = str(item.get("announcementTitle") or "").strip()
            if not re.search(r"20\d{2}年年度报告", title):
                continue
            if any(bad in title for bad in exclude_terms):
                continue
            ts = item.get("announcementTime") or 0
            try:
                published = datetime.fromtimestamp(float(ts) / 1000, _CHINA_TZ).date()
            except (TypeError, ValueError, OSError) as exc:
                # Undated announcements cannot establish point-in-time visibility.
                _LOGGER.warning("cninfo.annual invalid publication timestamp type=%s", type(exc).__name__)
                continue
            if not (start <= published <= target):
                continue
            path = str(item.get("adjunctUrl") or "").strip()
            if not path or not path.lower().endswith(".pdf"):
                continue
            url = f"https://static.cninfo.com.cn/{path.lstrip('/')}"
            year_m = re.search(r"(20\d{2})年年度报告", title)
            report_year = int(year_m.group(1)) if year_m else 0
            candidates.append((report_year, published.isoformat(), title, url))

        if not candidates:
            return None
        candidates.sort(key=lambda r: (r[0], r[1]), reverse=True)
        _, published_at, title, url = candidates[0]

        with _REPORT_CACHE_LOCK:
            cached = _REPORT_CACHE.get(url)
            if cached is not None:
                return dict(cached)

        cache_dir = disclosure_cache_directory("cninfo_annual_reports")
        url_hash = hashlib.sha256(url.encode("utf-8")).hexdigest()[:24]
        cache_path = (cache_dir / f"{url_hash}.json") if cache_dir else None
        lock_path = (cache_dir / f"{url_hash}.lock") if cache_dir else None

        if cache_path is not None:
            disk_hit = _read_disk_report(cache_path)
            if disk_hit is not None:
                with _REPORT_CACHE_LOCK:
                    _REPORT_CACHE[url] = dict(disk_hit)
                return dict(disk_hit)

        lock_fh = None
        try:
            if lock_path is not None:
                lock_fh = open(lock_path, "w", encoding="utf-8")
                fcntl.flock(lock_fh.fileno(), fcntl.LOCK_EX)
                disk_hit = _read_disk_report(cache_path)
                if disk_hit is not None:
                    with _REPORT_CACHE_LOCK:
                        _REPORT_CACHE[url] = dict(disk_hit)
                    return dict(disk_hit)

            pdf_resp = session.get(url, headers=_CNINFO_HEADERS, timeout=timeout, allow_redirects=False)
            pdf_resp.raise_for_status()
            content = pdf_resp.content
            if not content.startswith(b"%PDF") or len(content) > 40 * 1024 * 1024:
                raise ValueError("invalid annual report PDF response")

            from pypdf import PdfReader

            reader = PdfReader(BytesIO(content), strict=False)
            # Section III (核心竞争力分析 + 前五名客户) appears in the first ~100 pages
            # of CSRC annual reports. Extract incrementally and early-stop as soon as both
            # targets are located so we skip ~250 pages of financial footnotes.
            max_pages = min(len(reader.pages), 140)
            pages: list[str] = []
            for idx in range(max_pages):
                pages.append(reader.pages[idx].extract_text() or "")
                if (idx + 1) % 20 == 0 and idx + 1 >= 40:
                    core_now = _extract_core_competitiveness(pages)
                    client_now = _extract_client_concentration(pages)
                    if core_now.get("found") and client_now is not None:
                        break
            parsed = parse_annual_report_pages(pages, title=title, published_at=published_at, url=url)
            parsed["page_count"] = len(reader.pages)
            parsed["parser_version"] = _ANNUAL_REPORT_PARSER_VERSION
            if cache_path is not None:
                publish_disclosure(cache_path, parsed)
            with _REPORT_CACHE_LOCK:
                _REPORT_CACHE[url] = dict(parsed)
            return parsed
        finally:
            if lock_fh is not None:
                try:
                    fcntl.flock(lock_fh.fileno(), fcntl.LOCK_UN)
                except (OSError, ValueError) as exc:
                    _LOGGER.warning("cninfo.annual unlock failed type=%s", type(exc).__name__)
                try:
                    lock_fh.close()
                except (OSError, ValueError) as exc:
                    _LOGGER.warning("cninfo.annual close failed type=%s", type(exc).__name__)
    finally:
        session.close()
