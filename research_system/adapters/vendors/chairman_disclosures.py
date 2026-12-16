"""Conservative, dated chairman succession evidence from issuer disclosures.

The catalog must be complete before absence can mean no disclosed change.
PDFs are data, never instructions. Unrecognized/ambiguous material stays a gap.
"""
from __future__ import annotations

import hashlib
import json
import logging
import re
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import date, datetime, timedelta
from io import BytesIO
from itertools import count
from pathlib import Path
from zoneinfo import ZoneInfo

from research_system.adapters.vendors.disclosure_cache import (
    disclosure_cache_directory,
    publish_disclosure,
)
from research_system.common.records import parse_required_list

_LOGGER = logging.getLogger(__name__)
_FAILURES = count(1)

POLICY = "chairman-tushare-cninfo-native-v2"
PROVIDER = "cninfo_chairman_disclosures"
GROUP = {"chairman_turnover", "chairman_terms", "chairman_coverage", "chairman_disclosure_evidence"}
CATALOG_URL = "https://www.cninfo.com.cn/new/hisAnnouncement/query"
_DATE = r"(20\d{2})年(\d{1,2})月(\d{1,2})日"
_RELEVANT = re.compile(r"年度报告|半年度报告|董事会第.*会议决议|换届|董事长|任免|聘任|辞职|人事变动|董事(?:(?!股份|持股).){0,25}(?:变动|变更|离任|调整)|高级管理人员(?:(?!股份|持股).){0,12}(?:变动|调整)")


def _compact(text):
    return re.sub(r"\s+", "", text)


def _day(groups):
    try:
        return date(*map(int, groups)).isoformat()
    except (ValueError, TypeError) as exc:
        # Unparseable calendar text is not evidence of an appointment date.
        _LOGGER.debug("cninfo.chairman invalid appointment date type=%s", type(exc).__name__)
        return None


def _timeout(deadline):
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise TimeoutError("chairman disclosure deadline exhausted")
    return min(15.0, remaining)


def _load_cninfo_stock_list(session, headers, deadline, *, use_disk_cache: bool):
    cache_path = None
    cache_dir = disclosure_cache_directory("cninfo_disclosures") if use_disk_cache else None
    if cache_dir is not None:
        try:
            cache_path = cache_dir / "szse_stock_list.json"
            if cache_path.is_file() and (time.time() - cache_path.stat().st_mtime) < 24 * 3600:
                data = json.loads(cache_path.read_text(encoding="utf-8"))
                if isinstance(data, list) and data:
                    return data
        except (OSError, ValueError, TypeError, RecursionError) as exc:
            # Leave an unreadable index untouched on this request.
            _LOGGER.warning("cninfo.stock_list cache read failed type=%s", type(exc).__name__)
            cache_path = None
    response = session.get("https://www.cninfo.com.cn/new/data/szse_stock.json",
                           headers=headers, timeout=_timeout(deadline), allow_redirects=False)
    response.raise_for_status()
    stock_list = response.json()["stockList"]
    if cache_path is not None and isinstance(stock_list, list) and stock_list:
        publish_disclosure(cache_path, stock_list)
    return stock_list


def get_catalog(ticker, target, *, deadline, session=None):
    """Issuer-filtered, unfiltered-title catalog with complete pagination proof."""
    import requests

    code = str(ticker).split(".")[0]
    if not re.fullmatch(r"\d{6}", code):
        raise ValueError("unsupported chairman issuer")
    start = target - timedelta(days=365)
    own_session = session is None
    session = session or requests.Session()
    headers = {"User-Agent": "Mozilla/5.0", "Referer": "https://www.cninfo.com.cn/"}
    try:
        stock_list = _load_cninfo_stock_list(session, headers, deadline, use_disk_cache=own_session)
        company = next(r for r in stock_list if r["code"] == code)
        payload = dict(pageSize="30", column="szse" if ticker.endswith(".SZ") else "sse",
                       tabName="fulltext", plate="", stock=code + "," + company["orgId"],
                       searchkey="", secid="", category="", trade="", sortName="", sortType="",
                       seDate=f"{start.isoformat()}~{target.isoformat()}", isHLtitle="false")
        records, receipts, seen, expected = [], [], set(), None
        for page in range(1, 41):
            response = session.post(CATALOG_URL, data={**payload, "pageNum": str(page)},
                                    headers=headers, timeout=_timeout(deadline), allow_redirects=False)
            response.raise_for_status()
            body = response.json()
            rows, total = body["announcements"], int(body["totalAnnouncement"])
            parse_required_list(rows, lambda: ValueError("unstable chairman announcement catalog"))
            if expected is not None and total != expected:
                raise ValueError("unstable chairman announcement catalog")
            expected = total
            receipts.append({"page": page, "count": len(rows), "total": total,
                             "sha256": hashlib.sha256(response.content).hexdigest()})
            for row in rows:
                identifier = str(row["announcementId"])
                attachment = str(row.get("adjunctUrl") or "")
                match = re.fullmatch(r"finalpage/(20\d{2}-\d{2}-\d{2})/(\d+)\.[Pp][Dd][Ff]", attachment)
                published = datetime.fromtimestamp(float(row["announcementTime"])/1000,
                                                    ZoneInfo("Asia/Shanghai")).date()
                if (str(row["secCode"]) != code or identifier in seen or not match
                        or identifier != match[2] or match[1] != published.isoformat()
                        or not start <= published <= target):
                    raise ValueError("invalid chairman announcement catalog row")
                seen.add(identifier)
                records.append({"id": identifier, "title": str(row["announcementTitle"]),
                                "published_at": published.isoformat(), "issuer": company["zwjc"],
                                "url": "https://static.cninfo.com.cn/" + attachment})
            if len(records) == total:
                return {"complete": True, "start": start.isoformat(), "end": target.isoformat(),
                        "count": total, "receipts": receipts, "announcements": records,
                        "issuer": company["zwjc"], "security_code": code}
            if not rows or len(records) > total:
                raise ValueError("incomplete chairman announcement pagination")
        raise ValueError("chairman announcement page limit")
    finally:
        if own_session:
            session.close()


def _disclosure_disk_cache_path(url: str) -> Path | None:
    cache_dir = disclosure_cache_directory("cninfo_disclosures")
    if cache_dir is None:
        return None
    return cache_dir / f"{hashlib.sha256(url.encode('utf-8')).hexdigest()[:24]}.json"


def read_document(row, *, deadline):
    import requests
    from pypdf import PdfReader

    if not re.fullmatch(r"https://static\.cninfo\.com\.cn/finalpage/20\d{2}-\d{2}-\d{2}/\d+\.[Pp][Dd][Ff]", row["url"]):
        raise ValueError("invalid chairman document URL")
    cache_path = _disclosure_disk_cache_path(row["url"])
    if cache_path is not None and cache_path.is_file():
        try:
            cached = json.loads(cache_path.read_text(encoding="utf-8"))
            if (isinstance(cached, dict) and cached.get("url") == row["url"]
                    and isinstance(cached.get("pages"), list) and cached["pages"]
                    and row["issuer"] in _compact("".join(cached["pages"][:4]))):
                return {**row, "pages": cached["pages"], "sha256": cached.get("sha256", "")}
        except (OSError, ValueError, TypeError, RecursionError) as exc:
            # Unreadable pages cannot prove issuer identity.
            _LOGGER.warning("cninfo.chairman cache read failed type=%s", type(exc).__name__)
    content = None
    last_exc: Exception | None = None
    for attempt in range(2):
        try:
            with requests.get(row["url"], stream=True, timeout=_timeout(deadline), allow_redirects=False) as response:
                response.raise_for_status()
                if response.status_code != 200:
                    raise ValueError("unexpected chairman document response")
                chunks, size = [], 0
                for chunk in response.iter_content(65536):
                    _timeout(deadline)
                    size += len(chunk)
                    if size > 25 * 1024 * 1024:
                        raise ValueError("chairman document byte limit")
                    chunks.append(chunk)
            content = b"".join(chunks)
            break
        except requests.RequestException as exc:
            last_exc = exc
            if attempt == 0 and deadline - time.monotonic() > 6.0:
                time.sleep(0.5)
                continue
            raise
    if content is None:
        raise last_exc or ValueError("chairman document empty")
    if not content.startswith(b"%PDF"):
        raise ValueError("chairman document is not PDF")
    reader = PdfReader(BytesIO(content), strict=False)
    if len(reader.pages) > 500:
        raise ValueError("chairman document page limit")
    pages = []
    for page in reader.pages:
        _timeout(deadline)
        pages.append(page.extract_text() or "")
    if not pages or row["issuer"] not in _compact("".join(pages[:4])):
        raise ValueError("chairman document issuer mismatch")
    digest = hashlib.sha256(content).hexdigest()
    if cache_path is not None:
        publish_disclosure(cache_path, {"url": row["url"], "sha256": digest, "pages": pages})
    return {**row, "pages": pages, "sha256": digest}


def analyze_documents(catalog, documents, target):
    """Extract supported template facts; never infer zero from search emptiness.

    A zero needs a dated annual-report term spanning the window start, every
    relevant catalog document read, a recent affirmative chair observation,
    and no unresolved resignation/change signal. Unsupported layouts fail shut.
    """
    start = target - timedelta(days=365)
    coverage = {"start": start.isoformat(), "end": target.isoformat(),
                "status": "insufficient_evidence", "complete_history_claimed": False,
                "basis": "public_disclosures", "policy": POLICY,
                "catalog_complete": catalog.get("complete") is True,
                "catalog_count": catalog.get("count"), "catalog_receipts": catalog.get("receipts", [])}
    result = {"chairman_coverage": coverage}
    rows = catalog.get("announcements", [])
    required = {r["id"] for r in rows if _RELEVANT.search(r["title"]) and "摘要" not in r["title"]}
    docs = {d["id"]: d for d in documents}
    if (not catalog.get("complete") or catalog.get("start") != start.isoformat()
            or catalog.get("end") != target.isoformat() or len(rows) != catalog.get("count")
            or not required or required != set(docs)):
        coverage["reason"] = "catalog_or_document_coverage_incomplete"
        return result
    observations, anchors, evidence, warnings = [], [], [], []
    for doc in documents:
        before_observations = len(observations)
        published = date.fromisoformat(doc["published_at"])
        if not start <= published <= target or not doc.get("pages"):
            coverage["reason"] = "invalid_publication_cutoff_or_empty_document"
            return result
        text = _compact("\n".join(doc["pages"]))
        if catalog.get("issuer") not in _compact("".join(doc["pages"][:4])):
            coverage["reason"] = "issuer_mismatch"
            return result
        base = {"announcement_id": doc["id"], "title": doc["title"], "url": doc["url"],
                "published_at": doc["published_at"], "sha256": doc.get("sha256")}
        # Remove vice/honorary/assistant titles before looking for chairman
        # departure. These events must never become chairman turnover.
        chair_text = re.sub(r"副董事长|名誉董事长|荣誉董事长|董事长助理", "其他职务", text)
        if re.search(r"(?:辞去|辞任|不再担任|免去)[^。；;]{0,35}董事长|董事长[^。；;]{0,20}(?:辞职|辞任|离任|辞去|免职|不再担任|不再任职|卸任)", chair_text):
            warnings.append({**base, "reason": "chairman_departure_requires_review"})
        for page_num, raw in enumerate(doc["pages"], 1):
            compact = _compact(raw)
            # An annual personnel table is the baseline, not a name found in
            # a subsidiary biography or a generic 'company head' signature.
            if re.search(r"20\d{2}年年度报告", doc["title"]):
                pattern = (r"(?:^|\n)([\u4e00-\u9fff]{1,4}(?:\s*\n[\u4e00-\u9fff]{1,3})?)\s+[男女]\s+\d{1,3}\s+"
                           r"(.{0,100}?)现任\s+(20\d{2})\s*年\s*(\d{1,2})\s*月\s*(\d{1,2})\s*日\s*至今")
                for match in re.finditer(pattern, raw, re.S):
                    name, role = _compact(match[1]), _compact(match[2])
                    begin = _day(match.groups()[2:])
                    if "董事长" not in role or any(x in role for x in ("副董事长", "名誉", "荣誉", "助理")) or not begin:
                        continue
                    period = date(int(re.search(r"(20\d{2})年年度报告", doc["title"])[1]), 12, 31)
                    if date.fromisoformat(begin) <= start <= period < published:
                        anchor = {"name": name, "begin_date": begin, "period_end": period.isoformat(), **base, "page": page_num}
                        anchors.append(anchor)
                        evidence.append({**anchor, "kind": "annual_current_chairman_term"})
            for match in re.finditer(r"会议由(?:公司)?董事长([\u4e00-\u9fff]{2,4}?)(?:先生|女士)?主持", compact):
                observation = {"name": match[1], "kind": "meeting_chairman", **base, "page": page_num}
                observations.append(observation)
                evidence.append(observation)
            if "换届" in doc["title"] and "董事会组成情况" in compact and page_num <= 3:
                for match in re.finditer(r"[:：、]([\u4e00-\u9fff]{2,4}?)(?:先生|女士)?[（(]董事长[）)]", compact):
                    observation = {"name": match[1], "kind": "board_roster_chairman", **base, "page": page_num}
                    observations.append(observation)
                    evidence.append(observation)
            for match in re.finditer(r"选举([\u4e00-\u9fff]{2,4}?)(?:先生|女士)?(?:为|担任)(?:公司|本公司)?第[一二三四五六七八九十\d]+届董事会董事长", compact):
                dates = re.findall(_DATE + r"(?:上午|下午|晚间)?[，,]?(?:会议如期|公司召开|召开)", text)
                effective = _day(dates[0]) if len(set(dates)) == 1 else None
                event = {"name": match[1], "kind": "chairman_elected", "effective_date": effective, **base, "page": page_num}
                observations.append(event)
                evidence.append(event)
        if not re.search(r"年度报告|半年度报告", doc["title"]):
            elected = any(o["kind"] in {"chairman_elected", "board_roster_chairman"} for o in observations[before_observations:])
            if re.search(r"(?:选举|聘任|任命|推举|改选|出任|接任).{0,45}董事长", chair_text) and not elected:
                warnings.append({**base, "reason": "unrecognized_chairman_election"})
            if "董事长" in re.sub(r"副董事长|名誉董事长|荣誉董事长|董事长助理", "", doc["title"]) and len(observations) == before_observations:
                warnings.append({**base, "reason": "unrecognized_chairman_announcement"})
    result["chairman_disclosure_evidence"] = evidence
    coverage.update(documents_read=len(documents), relevant_documents=len(required), unresolved=warnings)
    if not anchors or len({a["name"] for a in anchors}) != 1:
        coverage["reason"] = "no_unambiguous_window_start_chairman"
        return result
    baseline = anchors[0]["name"]
    ordered = sorted(observations, key=lambda x: (x["published_at"], x["kind"] != "chairman_elected"))
    changes, reappointments, current = [], [], baseline
    for observation in ordered:
        if observation["kind"] == "chairman_elected":
            effective = observation.get("effective_date")
            if observation["name"] != current:
                if not effective or not start <= date.fromisoformat(effective) <= date.fromisoformat(observation["published_at"]):
                    warnings.append({"reason": "unresolved_change_effective_date", **observation})
                    continue
                changes.append({"from": current, "to": observation["name"], "effective_date": effective,
                                "ann_date": observation["published_at"], "announcement_id": observation["announcement_id"]})
                current = observation["name"]
            else:
                reappointments.append(observation)
        elif observation["name"] != current:
            warnings.append({"reason": "unresolved_chairman_identity", **observation})
    recent = any(o["name"] == current and date.fromisoformat(o["published_at"]) >= target - timedelta(days=60)
                 for o in observations)
    if warnings or not recent:
        coverage["reason"] = "unresolved_events" if warnings else "no_recent_affirmative_chairman_evidence"
        return result
    # An explicit display value survives native empty-list normalization.
    result["chairman_turnover"] = changes or "近一年未发现董事长人员变更（0次，依据已披露公告核验）"
    result["chairman_terms"] = anchors
    coverage.update(status="disclosed_changes" if changes else "no_disclosed_change", change_count=len(changes),
                    chairman=current, reappointment_count=len({(r["name"], r.get("effective_date") or r["published_at"]) for r in reappointments}),
                    complete_history_claimed=False, catalog_review_complete=True,
                    limitation="公开披露材料核验，不包含未披露事项；同一人换届连任不算人员变更")
    return result


def complete_cninfo(data, field_sources, *, ticker, target, trace):
    from ..tushare.observations import has_data
    from .uzi_request_timeout import remaining_request_budget

    if has_data(data.get("chairman_turnover")):
        return data, field_sources, False
    attempt = {"source_id": "cninfo", "provider_id": PROVIDER, "field": "chairman_turnover",
               "as_of_date": target.isoformat()}
    remaining = remaining_request_budget()
    budget = min(90.0, max(0.0, remaining - 10.0)) if remaining is not None else 90.0
    try:
        from research_system.adapters.finance import finance

        SOURCE_DEADLINE = finance.native_sources.SOURCE_DEADLINE
        worker_deadline = SOURCE_DEADLINE.get()
        if worker_deadline is not None:
            worker_rem = max(0.0, worker_deadline - time.monotonic() - 5.0)
            budget = min(budget, worker_rem)
    except (ImportError, LookupError, TypeError, ValueError, OverflowError) as exc:
        # A native worker may be absent; keep the outer request budget.
        _LOGGER.warning("cninfo.chairman worker deadline unavailable type=%s", type(exc).__name__)
    deadline = time.monotonic() + budget
    attempt["budget_seconds"] = round(budget, 3)
    documents = []
    try:
        catalog = get_catalog(ticker, target, deadline=deadline)
        selected = [r for r in catalog["announcements"] if _RELEVANT.search(r["title"]) and "摘要" not in r["title"]]
        attempt.update(catalog_count=catalog["count"], relevant_documents=len(selected), catalog_complete=True)
        if len(selected) > 40:
            raise ValueError("chairman relevant document limit")
        # Fetch independent public PDFs concurrently within the same deadline.
        # One failed document prevents a zero; never silently drop slow PDFs.
        with ThreadPoolExecutor(max_workers=5) as pool:
            pending = [pool.submit(read_document, row, deadline=deadline) for row in selected]
            try:
                for future in as_completed(pending, timeout=max(.001, deadline-time.monotonic())):
                    documents.append(future.result())
            finally:
                for future in pending:
                    future.cancel()
        acquired = analyze_documents(catalog, documents, target)
        available = has_data(acquired.get("chairman_turnover"))
        trace.append({**attempt, "status": "available" if available else "insufficient_evidence",
                      "elapsed_seconds": round(time.monotonic() - deadline + budget, 3),
                      "catalog_count": catalog["count"], "documents_read": len(documents),
                      "reason": acquired["chairman_coverage"].get("reason")})
    except Exception as exc:  # noqa: BLE001 - isolate one issuer's concurrent PDF requests and third-party decoding
        _LOGGER.error("cninfo.chairman failed type=%s count=%d", type(exc).__name__, next(_FAILURES))
        trace.append({**attempt, "status": "provider_unavailable", "documents_read": len(documents),
                      "elapsed_seconds": round(time.monotonic() - deadline + budget, 3),
                      "error_type": type(exc).__name__})
        return data, field_sources, False
    if not available:
        # Preserve earlier term evidence but expose why this fallback failed.
        return {**data, "chairman_disclosure_attempt": acquired}, field_sources, False
    updated = {k: v for k, v in data.items() if k not in GROUP}
    updated.update(acquired)
    sources = {k: v for k, v in field_sources.items() if k.split(".")[0] not in GROUP}
    for key in acquired:
        sources[key] = {"provider": PROVIDER, "origin": "derived", "method": POLICY,
                        "source_interface": CATALOG_URL, "source_fields": ["annual_report", "board_resolutions"],
                        "as_of_date": target.isoformat()}
    return updated, sources, True
