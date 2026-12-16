from __future__ import annotations

import hashlib
import html
import json
import re
import time
from datetime import date, datetime, timedelta
from typing import Any, cast
from zoneinfo import ZoneInfo

import akshare as ak

from research_system.adapters.vendors.provider_execution import (
    RESPONSE_ERRORS,
    record_source_failure,
)
from research_system.common.records import parse_required_list, parse_required_record


class CninfoNoticeAdapter:
    vendor_name = "cninfo"
    fulltext_endpoint = "https://www.cninfo.com.cn/new/fulltextSearch/full"

    def search_public_documents(
        self, *, query: str, start_date: date, end_date: date,
        deadline: float, page_size: int = 50, max_pages: int = 2, get=None,
    ) -> dict[str, object]:
        """Search announcement bodies across issuers, with bounded pagination.

        Unlike hisAnnouncement/query, this endpoint searches PDF contents, so
        an industry observation can be found in another issuer's disclosure.
        The listing receipt proves publication; it does not certify a number
        quoted by that issuer as an independently measured industry statistic.
        """
        import requests
        get = get or requests.get
        page_size = max(1, min(50, page_size))
        max_pages = max(1, min(3, max_pages))
        results, trace, seen = [], [], set()
        for page in range(1, max_pages + 1):
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                trace.append({"provider_id": "cninfo_announcement_fulltext", "query": query,
                              "page": page, "status": "timeout"})
                break
            params = {"searchkey": query, "sdate": start_date.isoformat(),
                      "edate": end_date.isoformat(), "isfulltext": "true",
                      "sortName": "nothing", "sortType": "desc", "pageNum": page,
                      "pageSize": page_size, "type": ""}
            try:
                response = get(self.fulltext_endpoint, params=params,
                               headers={"Referer": "https://www.cninfo.com.cn/new/fulltextSearch"},
                               timeout=min(6, remaining), allow_redirects=False)
                response.raise_for_status()
                if response.status_code != 200:
                    raise ValueError("unexpected announcement search response")
                payload = parse_required_record(response.json(), lambda: ValueError("invalid announcement search schema"))
                rows = parse_required_list(payload.get("announcements"), lambda: ValueError("invalid announcement search schema"))
                receipt = hashlib.sha256(json.dumps(payload, ensure_ascii=False, sort_keys=True).encode()).hexdigest()
                total = int(cast(str | int, payload.get("totalAnnouncement") or payload.get("totalRecordNum") or 0))
                rejected = 0
                for row in rows:
                    if not isinstance(row, dict):
                        rejected += 1
                        continue
                    identifier = str(row.get("announcementId") or "")
                    attachment = str(row.get("adjunctUrl") or "")
                    # Only the publisher's actual attachment format is accepted.
                    match = re.fullmatch(r"finalpage/(20\d{2}-\d{2}-\d{2})/(\d+)\.[Pp][Dd][Ff]", attachment)
                    try:
                        published = datetime.fromtimestamp(float(row["announcementTime"])/1000,
                                                           ZoneInfo("Asia/Shanghai")).date()
                        attachment_date = date.fromisoformat(match.group(1)) if match else None
                    except (KeyError, ValueError, TypeError, OverflowError, OSError):
                        published, attachment_date = None, None
                    if (not match or identifier != match.group(2) or published != attachment_date
                        or published is None or not start_date <= published <= end_date):
                        rejected += 1
                        continue
                    if identifier in seen:
                        continue
                    seen.add(identifier)
                    def plain(value):
                        return re.sub(r"\s+", " ", html.unescape(re.sub(r"<[^>]+>", "", str(value or "")))).strip()
                    results.append({"url": "https://static.cninfo.com.cn/" + attachment,
                                    "title": plain(row.get("announcementTitle")),
                                    "body": plain(row.get("announcementContent")),
                                    "published_at": published.isoformat(),
                                    "provider_id": "cninfo_announcement_fulltext",
                                    "announcement_id": identifier, "security_code": row.get("secCode"),
                                    "issuer": row.get("secName"), "catalog_url": self.fulltext_endpoint,
                                    "catalog_query": query, "catalog_page": page, "catalog_receipt_sha256": receipt})
                trace.append({"provider_id": "cninfo_announcement_fulltext", "query": query,
                              "page": page, "status": "available" if rows else "no_results",
                              "count": len(rows), "rejected_count": rejected, "total": total,
                              "truncated": total > page * page_size,
                              "catalog_receipt_sha256": receipt})
                if not rows or len(rows) < page_size or (total and page * page_size >= total):
                    break
            except RESPONSE_ERRORS as exc:
                record_source_failure("cninfo.fulltext", exc)
                trace.append({"provider_id": "cninfo_announcement_fulltext", "query": query,
                              "page": page, "status": "provider_unavailable", "error_type": type(exc).__name__})
                break
        return {"results": results, "source_trace": trace}

    def get_notice_snapshot(
        self, *, symbol: str, as_of_date: date | None = None
    ) -> dict[str, object]:
        end_date = as_of_date or date.today()
        begin_date = end_date - timedelta(days=30)
        notice_df = ak.stock_zh_a_disclosure_report_cninfo(
            symbol=symbol,
            start_date=begin_date.strftime("%Y%m%d"),
            end_date=end_date.strftime("%Y%m%d"),
        )
        if notice_df.empty:
            raise ValueError(f"no notice data returned for symbol {symbol}")

        latest = notice_df.iloc[0].to_dict()
        return {
            "symbol": symbol,
            "window_start": begin_date.isoformat(),
            "window_end": end_date.isoformat(),
            "latest_notice": {
                str(k): self._normalize_value(v) for k, v in latest.items()
            },
            "recent_notices": [
                {str(k): self._normalize_value(v) for k, v in row.items()}
                for row in notice_df.head(5).to_dict(orient="records")
            ],
            "notice_count": int(len(notice_df)),
        }

    def _normalize_value(self, value: Any) -> Any:
        # Optional scalar conversion on third-party DataFrame cell types.
        if hasattr(value, "item"):
            try:
                return value.item()
            except (ValueError, TypeError, OverflowError, IndexError) as exc:
                record_source_failure("cninfo.cell", exc)
                return str(value)
        return value
