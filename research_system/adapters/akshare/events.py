from __future__ import annotations

import re
import threading
from collections.abc import Callable
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from typing import TypedDict
from zoneinfo import ZoneInfo

import requests

from research_system.adapters.vendors.tushare_native_rules import native_event_signals

_CHINA_TZ = ZoneInfo("Asia/Shanghai")
_CNINFO_STOCK_LIST_URL = "https://www.cninfo.com.cn/new/data/szse_stock.json"
CNINFO_QUERY_URL = "https://www.cninfo.com.cn/new/hisAnnouncement/query"
CNINFO_HEADERS = {
    "User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36",
    "Accept": "application/json",
    "Origin": "https://www.cninfo.com.cn",
    "Referer": "https://www.cninfo.com.cn/new/commonUrl/pageOfSearch?url=disclosure/list/search",
}
_ORG_ID_LOCK = threading.Lock()
_ORG_ID_CACHE: dict[str, str] = {}


class _Announcement(TypedDict):
    公告时间: str
    公告标题: str
    公告链接: str


class _Catalog(TypedDict):
    catalog_complete: bool
    total_announcements: int
    pages_fetched: int


@dataclass(frozen=True)
class _Window:
    code: str
    org_id: str
    column: str
    start: str
    end: str


def _parse_issuers(response: requests.Response) -> dict[str, str]:
    stocks = response.json()
    if not stocks:
        return {}
    return {
        str(item["code"]).strip(): str(item["orgId"]).strip()
        for item in stocks.get("stockList") or []
        if isinstance(item, dict) and item.get("code") and item.get("orgId")
    }


def _parse_announcement(
    item: dict[str, str | int | float | None], window: _Window
) -> tuple[str, _Announcement] | None:
    if str(item.get("secCode") or "").strip() != window.code:
        return None
    timestamp = item.get("announcementTime")
    if not timestamp:
        return None
    try:
        published = datetime.fromtimestamp(float(timestamp) / 1000, _CHINA_TZ).strftime(
            "%Y-%m-%d"
        )
    except (TypeError, ValueError, OSError):
        # An invalid provider timestamp cannot confirm publication inside the window.
        published = None
    if not published or not window.start <= published <= window.end:
        return None
    title = str(item.get("announcementTitle") or "").strip()
    path = str(item.get("adjunctUrl") or "").strip()
    url = f"https://static.cninfo.com.cn/{path.lstrip('/')}" if path else ""
    ann_id = str(item.get("announcementId") or "").strip()
    key = ann_id or f"{published}|{title}|{url}"
    return key, {"公告时间": published, "公告标题": title, "公告链接": url}


def _parse_page(
    response: requests.Response,
) -> tuple[list[dict[str, str | int | float | None]], int]:
    # The existing catalog contract treats an omitted count as zero.
    body = response.json()
    if not body:
        return [], 0
    return body.get("announcements") or [], int(body.get("totalAnnouncement") or 0)


def _coverage(
    meta: _Catalog, start_date: date, target: date, count: int
) -> dict[str, object]:
    complete = meta["catalog_complete"]
    return {
        "provider": "cninfo_events",
        "start": start_date.isoformat(),
        "end": target.isoformat(),
        "window_days": 180,
        "catalog_complete": complete,
        "total_announcements": meta["total_announcements"] or count,
        "fetched_count": count,
        "pages_fetched": meta["pages_fetched"],
        "evaluated_sample_count": min(count, 20),
        "signal_extraction_method": "pinned_uzi_fetch_events_title_keywords",
        "signal_extraction_complete": complete,
        "absence_scope": (
            "no matching title in top-20 observed disclosures, "
            "not proof of no company event/risk"
        ),
    }


def _empty_events(
    symbol: str, coverage: dict[str, object], complete: bool
) -> dict[str, object]:
    return {
        "symbol": symbol,
        "event_notices": [],
        "event_keywords": [],
        "recent_notices": [],
        "disclosures_count": 0,
        "event_timeline": [],
        "catalyst": [],
        "warnings": [],
        "events_query_coverage": coverage,
        "event_evidence_scope": (
            "180-day CNINFO issuer-filtered announcements (verified complete catalog)"
            if complete
            else "180-day CNINFO announcements (incomplete catalog)"
        ),
        "source_id": "cninfo",
        "observation_status": "verified_empty" if complete else "incomplete",
        "observation_window_days": 180,
    }


class AkShareEventsAdapter:
    vendor_name = "akshare"
    _MAX_PAGES = 20
    _PAGE_SIZE = 30

    def get_events_snapshot(
        self, *, symbol: str, as_of_date: date | None = None
    ) -> dict[str, object]:
        target = as_of_date or datetime.now(_CHINA_TZ).date()
        start_date = target - timedelta(days=180)
        rows, meta = self._cninfo_direct_with_meta(
            symbol=symbol,
            start_date=start_date,
            end_date=target,
        )
        coverage = _coverage(meta, start_date, target, len(rows))
        if not rows:
            return _empty_events(symbol, coverage, meta["catalog_complete"])
        notices = [
            {
                "date": row["公告时间"],
                "title": row["公告标题"],
                "url": row["公告链接"],
                "type": "cninfo 公告",
                "source": "cninfo",
            }
            for row in rows
        ]
        extract: Callable[[list[dict[str, str]]], dict[str, list[object]]] = (
            native_event_signals
        )
        signals = extract(notices)
        timeline = [
            f"{row['date']} · {row['title'][:70]}"
            for row in notices[:30]
            if row["title"]
        ]
        return {
            "symbol": symbol,
            "event_notices": rows[:10],
            "event_keywords": self._extract_event_keywords(rows),
            "recent_notices": notices[:20],
            "disclosures_count": len(notices),
            "event_timeline": timeline,
            "catalyst": list(signals["catalyst"]),
            "warnings": list(signals["warnings"]),
            "events_query_coverage": coverage,
            "event_evidence_scope": (
                "180-day CNINFO issuer-filtered announcements; "
                "catalyst/warnings extracted by pinned UZI keyword rules on latest 20 notices"
            ),
            "source_id": "cninfo",
            "observation_status": "verified_non_empty",
            "observation_window_days": 180,
        }

    def lookup_org_id(self, code: str, session: requests.Session) -> str:
        with _ORG_ID_LOCK:
            cached = _ORG_ID_CACHE.get(code)
            if cached:
                return cached
        response = session.get(
            _CNINFO_STOCK_LIST_URL,
            headers=CNINFO_HEADERS,
            timeout=15,
            allow_redirects=False,
        )
        response.raise_for_status()
        mapping = _parse_issuers(response)
        if mapping:
            with _ORG_ID_LOCK:
                _ORG_ID_CACHE.update(mapping)
        org_id = mapping.get(code)
        if not org_id:
            raise ValueError(f"cninfo orgId not found for security code {code}")
        return org_id

    def _cninfo_direct(
        self,
        *,
        symbol: str,
        limit: int,
        start_date: date,
        end_date: date,
    ) -> list[_Announcement]:
        rows, _ = self._cninfo_direct_with_meta(
            symbol=symbol, start_date=start_date, end_date=end_date, limit=limit
        )
        return rows

    def _fetch_page(
        self, session: requests.Session, window: _Window, page: int
    ) -> tuple[list[dict[str, str | int | float | None]], int]:
        response = session.post(
            CNINFO_QUERY_URL,
            data={
                "pageNum": page,
                "pageSize": self._PAGE_SIZE,
                "column": window.column,
                "tabName": "fulltext",
                "plate": "",
                "stock": f"{window.code},{window.org_id}",
                "searchkey": "",
                "secid": "",
                "category": "",
                "trade": "",
                "seDate": f"{window.start}~{window.end}",
                "sortName": "",
                "sortType": "",
                "isHLtitle": "false",
            },
            headers=CNINFO_HEADERS,
            timeout=15,
            allow_redirects=False,
        )
        response.raise_for_status()
        return _parse_page(response)

    def _read_catalog(
        self, session: requests.Session, window: _Window, limit: int | None
    ) -> tuple[list[_Announcement], _Catalog]:
        rows: list[_Announcement] = []
        seen: set[str] = set()
        expected_total = 0
        pages_fetched = 0
        complete = False
        for page in range(1, self._MAX_PAGES + 1):
            items, total = self._fetch_page(session, window, page)
            if page == 1:
                expected_total = total
            pages_fetched += 1
            for item in items:
                parsed = _parse_announcement(item, window)
                if parsed is None:
                    continue
                key, notice = parsed
                if key not in seen:
                    seen.add(key)
                    rows.append(notice)
            if not items or len(rows) >= total:
                complete = len(rows) >= total
                break
            if limit is not None and len(rows) >= limit:
                rows = rows[:limit]
                break
        return rows, {
            "catalog_complete": complete,
            "total_announcements": expected_total,
            "pages_fetched": pages_fetched,
        }

    def _cninfo_direct_with_meta(
        self,
        *,
        symbol: str,
        start_date: date,
        end_date: date,
        limit: int | None = None,
    ) -> tuple[list[_Announcement], _Catalog]:
        raw = str(symbol).strip().upper()
        match = re.search(r"(\d{6})", raw)
        if not match:
            return [], {
                "catalog_complete": False,
                "total_announcements": 0,
                "pages_fetched": 0,
            }
        code = match.group(1)
        if code.startswith(("000", "001", "002", "003", "3")):
            column = "szse"
        elif code.startswith(("600", "601", "603", "605", "688", "689")):
            column = "sse"
        else:
            column = "bse"
        session = requests.Session()
        try:
            org_id = self.lookup_org_id(code, session)
            window = _Window(
                code, org_id, column, start_date.isoformat(), end_date.isoformat()
            )
            return self._read_catalog(session, window, limit)
        finally:
            session.close()

    def _extract_event_keywords(self, rows: list[_Announcement]) -> list[str]:
        keywords = (
            "业绩",
            "合同",
            "中标",
            "回购",
            "激励",
            "临床",
            "注册",
            "合作",
            "减持",
            "增持",
        )
        hits: list[str] = []
        for row in rows:
            text = " ".join(str(value) for value in row.values())
            for keyword in keywords:
                if keyword in text and keyword not in hits:
                    hits.append(keyword)
        return hits
