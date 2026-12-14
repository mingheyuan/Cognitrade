from __future__ import annotations

import re
import threading
from datetime import date, datetime, timedelta
from typing import Any
from zoneinfo import ZoneInfo

import requests


_CHINA_TZ = ZoneInfo("Asia/Shanghai")
_CNINFO_STOCK_LIST_URL = "https://www.cninfo.com.cn/new/data/szse_stock.json"
_CNINFO_QUERY_URL = "https://www.cninfo.com.cn/new/hisAnnouncement/query"
_CNINFO_HEADERS = {
    "User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36",
    "Accept": "application/json",
    "Origin": "https://www.cninfo.com.cn",
    "Referer": "https://www.cninfo.com.cn/new/commonUrl/pageOfSearch?url=disclosure/list/search",
}
_ORG_ID_LOCK = threading.Lock()
_ORG_ID_CACHE: dict[str, str] = {}


class AkShareEventsAdapter:
    vendor_name = "akshare"
    _MAX_PAGES = 20
    _PAGE_SIZE = 30

    def get_events_snapshot(
        self, *, symbol: str, as_of_date: date | None = None
    ) -> dict[str, Any]:
        target = as_of_date or datetime.now(_CHINA_TZ).date()
        start_date = target - timedelta(days=180)
        rows, meta = self._cninfo_direct_with_meta(
            symbol=symbol,
            start_date=start_date,
            end_date=target,
        )
        notices = [
            {
                "date": str(row.get("公告时间") or ""),
                "title": str(row.get("公告标题") or ""),
                "url": str(row.get("公告链接") or ""),
                "type": "cninfo 公告",
                "source": "cninfo",
            }
            for row in rows
        ]
        from research_system.adapters.vendors.tushare_native_rules import (
            native_event_signals,
        )

        signals = native_event_signals(notices) if notices else {}
        catalysts = list(signals.get("catalyst") or [])
        warnings = list(signals.get("warnings") or [])
        complete = bool(meta.get("catalog_complete"))
        coverage = {
            "provider": "cninfo_events",
            "start": start_date.isoformat(),
            "end": target.isoformat(),
            "window_days": 180,
            "catalog_complete": complete,
            "total_announcements": int(meta.get("total_announcements") or len(notices)),
            "fetched_count": len(notices),
            "pages_fetched": int(meta.get("pages_fetched") or 0),
            "evaluated_sample_count": min(len(notices), 20),
            "signal_extraction_method": "pinned_uzi_fetch_events_title_keywords",
            "signal_extraction_complete": complete,
            "absence_scope": (
                "no matching title in top-20 observed disclosures, "
                "not proof of no company event/risk"
            ),
        }
        timeline = [
            f"{row['date']} · {row['title'][:70]}"
            for row in notices[:30]
            if row.get("title")
        ]
        if not rows:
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
        return {
            "symbol": symbol,
            "event_notices": rows[:10],
            "event_keywords": self._extract_event_keywords(rows),
            "recent_notices": notices[:20],
            "disclosures_count": len(notices),
            "event_timeline": timeline,
            "catalyst": catalysts,
            "warnings": warnings,
            "events_query_coverage": coverage,
            "event_evidence_scope": (
                "180-day CNINFO issuer-filtered announcements; "
                "catalyst/warnings extracted by pinned UZI keyword rules on latest 20 notices"
            ),
            "source_id": "cninfo",
            "observation_status": "verified_non_empty",
            "observation_window_days": 180,
        }

    def _lookup_org_id(self, code: str, session: requests.Session) -> str:
        with _ORG_ID_LOCK:
            cached = _ORG_ID_CACHE.get(code)
            if cached:
                return cached
        response = session.get(
            _CNINFO_STOCK_LIST_URL,
            headers=_CNINFO_HEADERS,
            timeout=15,
            allow_redirects=False,
        )
        response.raise_for_status()
        stock_list = (response.json() or {}).get("stockList") or []
        mapping = {
            str(item.get("code") or "").strip(): str(item.get("orgId") or "").strip()
            for item in stock_list
            if isinstance(item, dict) and item.get("code") and item.get("orgId")
        }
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
    ) -> list[dict[str, Any]]:
        rows, _ = self._cninfo_direct_with_meta(
            symbol=symbol, start_date=start_date, end_date=end_date, limit=limit
        )
        return rows

    def _cninfo_direct_with_meta(
        self,
        *,
        symbol: str,
        start_date: date,
        end_date: date,
        limit: int | None = None,
    ) -> tuple[list[dict[str, Any]], dict[str, Any]]:
        raw = str(symbol or "").strip().upper()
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
            org_id = self._lookup_org_id(code, session)
            rows: list[dict[str, Any]] = []
            seen: set[str] = set()
            expected_total: int | None = None
            pages_fetched = 0
            complete = False
            for page in range(1, self._MAX_PAGES + 1):
                response = session.post(
                    _CNINFO_QUERY_URL,
                    data={
                        "pageNum": page,
                        "pageSize": self._PAGE_SIZE,
                        "column": column,
                        "tabName": "fulltext",
                        "plate": "",
                        "stock": f"{code},{org_id}",
                        "searchkey": "",
                        "secid": "",
                        "category": "",
                        "trade": "",
                        "seDate": f"{start_date.isoformat()}~{end_date.isoformat()}",
                        "sortName": "",
                        "sortType": "",
                        "isHLtitle": "false",
                    },
                    headers=_CNINFO_HEADERS,
                    timeout=15,
                    allow_redirects=False,
                )
                response.raise_for_status()
                body = response.json() or {}
                items = body.get("announcements") or []
                total = int(body.get("totalAnnouncement") or 0)
                if expected_total is None:
                    expected_total = total
                pages_fetched += 1
                for item in items:
                    if str(item.get("secCode") or "").strip() != code:
                        continue
                    timestamp = item.get("announcementTime") or 0
                    try:
                        published = (
                            datetime.fromtimestamp(
                                float(timestamp) / 1000, _CHINA_TZ
                            ).strftime("%Y-%m-%d")
                            if timestamp
                            else ""
                        )
                    except (TypeError, ValueError, OSError):
                        published = ""
                    if not published or not (
                        start_date.isoformat() <= published <= end_date.isoformat()
                    ):
                        continue
                    title = str(item.get("announcementTitle") or "").strip()
                    path = str(item.get("adjunctUrl") or "").strip()
                    url = (
                        f"https://static.cninfo.com.cn/{path.lstrip('/')}"
                        if path
                        else ""
                    )
                    ann_id = str(item.get("announcementId") or "").strip()
                    dedupe_key = ann_id or f"{published}|{title}|{url}"
                    if dedupe_key in seen:
                        continue
                    seen.add(dedupe_key)
                    rows.append(
                        {
                            "公告时间": published,
                            "公告标题": title,
                            "公告链接": url,
                        }
                    )
                if not items or len(rows) >= total:
                    complete = len(rows) >= total or (total == 0 and not items)
                    break
                if limit is not None and len(rows) >= limit:
                    complete = len(rows) >= total
                    rows = rows[:limit]
                    break
            return rows, {
                "catalog_complete": complete,
                "total_announcements": expected_total or 0,
                "pages_fetched": pages_fetched,
            }
        finally:
            session.close()

    def _extract_event_keywords(self, rows: list[dict[str, Any]]) -> list[str]:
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
