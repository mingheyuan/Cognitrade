"""Search-first industry evidence shared by native and historical collection."""
from __future__ import annotations

import ast
import json
import logging
import re
import time
from concurrent.futures import ThreadPoolExecutor, wait
from copy import deepcopy
from datetime import date, datetime, timedelta
from functools import lru_cache
from io import BytesIO
from itertools import count
from pathlib import Path
from urllib.parse import urlsplit
from zoneinfo import ZoneInfo

from bs4 import ParserRejectedMarkup
from pypdf.errors import DependencyError, PyPdfError

from research_system.adapters.vendors.provider_execution import (
    RESPONSE_ERRORS,
    record_source_failure,
)
from research_system.common.records import iter_records, parse_record_field

from .uzi_web_search_adapter import UziWebSearchAdapter

FIELDS = ("growth", "tam", "penetration")
_LOGGER = logging.getLogger(__name__)
_FAILURES = count(1)


POLICY_VERSION = "industry-search-first-v3-cninfo-fallback"
_DOMAINS = ("semi.org", "semi.org.cn", "cninfo.com.cn", "stats.gov.cn", "miit.gov.cn",
            "cs.com.cn", "cnstock.com", "stcn.com", "nbd.com.cn")
_YEAR = re.compile(r"(?<!\d)(20\d{2})\s*年?")
_PERCENT = re.compile(r"([+\-]?\d{1,3}(?:\.\d+)?)\s*%")
_NUMBER = r"(?:\d{1,3}(?:,\d{3})+|\d+)(?:\.\d+)?"
_MONEY = re.compile(r"(?<![\d,])(?:\$\s*(" + _NUMBER + r")\s*(billion|million)|(" + _NUMBER + r")\s*(万亿|亿|万)\s*(美元|人民币|元))", re.I)
_GROWTH = re.compile(r"同比(?:增长|增速|下降|下滑|减少)?|增速|增长|下降|下滑|减少|CAGR|year.on.year|grow(?:th)?|increas\w*|decreas\w*|declin\w*", re.I)
_SEGMENT = re.compile(r"特殊涂层|零部件|刻蚀|清洗|检测|量测|测试|光刻|去胶")


def _normalize_text(text):
    # PDF line wraps frequently separate an industry name (半导体 设备).
    return re.sub(r"(?<=[\u4e00-\u9fff])\s+(?=[\u4e00-\u9fff])", "", text)


def _penetration_values(paragraph, industry, *, target):
    aliases = _aliases(industry)
    rates = list(re.finditer(r"国产化率|渗透率", paragraph))
    for index, rate in enumerate(rates):
        subject = paragraph[max(0, rate.start()-70):rate.start()]
        if not any(alias.lower() in subject.lower() for alias in aliases):
            continue
        subject = subject[max(subject.lower().rfind(alias.lower()) for alias in aliases):]
        if "半导体设备" in industry and _SEGMENT.search(subject):
            continue
        end = rates[index+1].start() if index+1 < len(rates) else len(paragraph)
        end = min(end, rate.end()+220)
        for match in _PERCENT.finditer(paragraph, rate.end(), end):
            number = float(match.group(1))
            if not 0 <= number <= 100:
                continue
            before = paragraph[rate.end():match.start()]
            # Inherit the subject across a multi-year comparison, but never
            # across a change to a different segment or another metric.
            if _SEGMENT.search(before) or re.search(r"份额|毛利率|增长率|同比|市占率", before):
                continue
            if re.search(r"\d+(?:\.\d+)?\s*[-—~～至]\s*$", before):
                continue  # A range is not an exact rate.
            local = paragraph[max(rate.end(), paragraph.rfind("%", rate.end(), match.start())+1):match.start()]
            # In "2025年...从2024年的16%跃升至21%", 21% belongs to
            # the statement's 2025 period, not the comparison base 2024.
            years = _YEAR.findall(local) or _YEAR.findall(paragraph[max(0, rate.start()-100):rate.start()])
            period = int(years[-1]) if years else None
            if period and period > target.year:
                continue
            after = paragraph[match.end():match.end()+8]
            if re.match(r"\s*[-—~～至]\s*\d", after):
                continue
            qualifier = "lower_bound" if re.match(r"\s*(?:以上|及以上)", after) else "upper_bound" if re.match(r"\s*(?:以下|及以下)", after) else "approximate" if re.search(r"约\s*$", before) else "exact"
            marker = {"lower_bound": "≥", "upper_bound": "≤", "approximate": "约", "exact": ""}[qualifier]
            if re.search(r"(?:超过|高于|突破)\s*$", before):
                qualifier, marker = "lower_bound_exclusive", ">"
            elif re.search(r"(?:不足|低于)\s*$", before):
                qualifier, marker = "upper_bound_exclusive", "<"
            around = paragraph[max(0, rate.start()-100):min(len(paragraph), match.end()+60)]
            yield {"value": ("国产化率 " if rate.group() == "国产化率" else "渗透率 ") + marker + match.group(1) + "%",
                   "metric_period": period, "metric_status": "forecast" if re.search(r"预计|预测|有望|forecast|expect", local + paragraph[max(0, rate.start()-100):rate.start()], re.I) else "reported",
                   "geography": "CN" if re.search(r"中国|国内|大陆|china", around, re.I) else "global" if re.search(r"全球|global|worldwide", around, re.I) else "unspecified",
                   "excerpt": around.strip(), "period_basis": "annual" if period else "unspecified",
                   "value_qualifier": qualifier}


@lru_cache(maxsize=1)
def _native_estimates():
    native = Path(__file__).resolve().parents[3] / "domain_packs/finance_ashare/vendor/uzi_3_9_2/scripts/fetch_industry.py"
    tree = ast.parse(native.read_text(encoding="utf-8"))
    node = next(n for n in tree.body if isinstance(n, ast.AnnAssign)
                and isinstance(n.target, ast.Name) and n.target.id == "INDUSTRY_ESTIMATES")
    return ast.literal_eval(node.value)


def native_estimate(industry):
    # Keep the pinned matching rule; the host changes its priority, not its values.
    if not industry:
        return {}
    for key, value in _native_estimates().items():
        if key in industry or industry in key or industry[:2] in key:
            return value
    return {}


def _trusted(url):
    try:
        parsed = urlsplit(url)
        host = (parsed.hostname or "").lower()
        return parsed.scheme in {"http", "https"} and parsed.port in (None, 80, 443) and any(
            host == domain or host.endswith("." + domain) for domain in _DOMAINS)
    except ValueError as exc:
        record_source_failure("industry.url", exc)
        return False


def _published(row):
    for value in (row.get("published_at"), row.get("date"), row.get("url")):
        text = str(value or "")
        match = re.search(r"(20\d{2})[-/年](\d{1,2})[-/月](\d{1,2})", text)
        if not match:
            match = re.search(r"/(20\d{2})(\d{2})(\d{2})(?:/|[._-])", text)
        if match:
            try:
                return date(*map(int, match.groups()))
            except ValueError as exc:
                record_source_failure("industry.publication_date", exc)
    return None


def _aliases(industry):
    values = [industry]
    if "半导体设备" in industry:
        values += ["半导体制造设备", "semiconductor equipment", "semiconductor manufacturing equipment"]
    return values


def extract_values(text, industry, *, target):
    """Extract industry observations, rejecting issuer earnings and mismatched segments.

    Preserve the period, geography and forecast status instead of silently
    treating every percentage as an annual, domestic, observed growth rate.
    """
    aliases = _aliases(industry)
    found = {}
    for paragraph in re.split(r"\n+|(?<=[。；])", _normalize_text(text)):
        paragraph = re.sub(r"\s+", " ", paragraph).strip()
        lower = paragraph.lower()
        if not paragraph or not any(alias.lower() in lower for alias in aliases):
            continue
        # A company's own profits, R&D or margins cannot satisfy industry growth.
        issuer = bool(re.search(r"归属于|研发投入|公司(?:营业收入|营收|净利润)|毛利率", paragraph))
        for candidate in _penetration_values(paragraph, industry, target=target):
            previous = found.get("penetration")
            if previous is None or (candidate["metric_period"] or 0) > (previous["metric_period"] or 0):
                found["penetration"] = candidate
        for field, pattern in (("growth", _PERCENT), ("tam", _MONEY)):
            for match in pattern.finditer(paragraph):
                before = paragraph[max(0, match.start()-180):match.start()]
                around = paragraph[max(0, match.start()-180):match.end()+80]
                if field == "growth":
                    cues = list(_GROWTH.finditer(before))
                    nearby = before[cues[-1].end():] if cues else ""
                    if (issuer or not cues or len(nearby) > 30 or "%" in nearby
                        or re.search(r"国产化率|渗透率|净利润|净利|毛利|研发", nearby)
                        or not re.search(r"行业|市场|销售|出货|支出|sales|billings|market", around, re.I)):
                        continue
                if field == "tam" and not re.search(r"规模|市场空间|销售额|销售总额|sales|market", before, re.I):
                    continue
                if field == "tam" and "半导体设备" in industry and _SEGMENT.search(before[-100:]):
                    continue
                year_context = before[-100:]
                years = [m.group(1) for m in _YEAR.finditer(year_context)
                         if not re.search(r"较|比|相对|versus\s*$", year_context[max(0, m.start()-5):m.start()], re.I)]
                period = int(years[-1]) if years else None
                after_year = re.match(r"\s*(?:[,，]\s*)?(?:in|for|于|至)\s*(20\d{2})\b", paragraph[match.end():], re.I)
                if after_year:
                    period = int(after_year.group(1))
                if period is not None and period > target.year:
                    continue
                basis = "quarter" if re.search(r"季度|Q[1-4]|quarter", around, re.I) else "half_year" if re.search(r"半年|H[12]|half.year", around, re.I) else "CAGR" if re.search(r"CAGR|复合增", around, re.I) else "annual" if period else "unspecified"
                # Quarterly billings support research but cannot stand in for
                # the native annual growth/market-size fields.
                if field in {"growth", "tam"} and basis in {"quarter", "half_year"}:
                    continue
                forecast = bool(re.search(r"预计|预测|有望|forecast|project|expect", around, re.I))
                if field == "tam":
                    if match.group(1):
                        value = f"{match.group(1).replace(',', '')} {'十亿美元' if match.group(2).lower() == 'billion' else '百万美元'}"
                    else:
                        value = f"{match.group(3).replace(',', '')} {match.group(4)}{match.group(5)}"
                else:
                    number = float(match.group(1))
                    number_text = match.group(1)
                    if field == "growth" and number > 0 and re.search(r"下降|下滑|减少|decreas|declin", cues[-1].group(), re.I):
                        number_text = "-" + number_text.lstrip("+")
                    value = number_text + "%"
                geography = "global" if re.search(r"全球|global|worldwide", around, re.I) else "CN" if re.search(r"中国|国内|大陆|china", around, re.I) else "unspecified"
                candidate = {"value": value, "metric_period": period, "metric_status": "forecast" if forecast else "reported",
                             "geography": geography, "excerpt": around.strip(),
                             "period_basis": basis}
                previous = found.get(field)
                if previous is None or (period or 0) > (previous["metric_period"] or 0):
                    found[field] = candidate
    return found


def _publisher_date(soup):
    """Only explicit publication metadata/header dates prove visibility."""
    for tag in soup.find_all("meta"):
        if str(tag.get("property") or tag.get("name") or "").lower() in {
            "article:published_time", "date", "pubdate", "publishdate", "dc.date"}:
            if value := tag.get("content"):
                return value
    for tag in soup.find_all("script", type="application/ld+json"):
        try:
            payload = json.loads(tag.string or tag.get_text())
        except (ValueError, TypeError) as exc:
            record_source_failure("industry.metadata", exc)
            continue
        nodes = payload if isinstance(payload, list) else [payload]
        nodes += payload.get("@graph", []) if isinstance(payload, dict) else []
        for node in iter_records(nodes):
            if node.get("datePublished"):
                return node["datePublished"]
    for tag in soup.find_all(["time", "span"]):
        if tag.name == "time" and tag.get("datetime"):
            return tag["datetime"]
        text = tag.get_text(" ", strip=True)
        parent_text = tag.parent.get_text(" ", strip=True)
        # SEMI China exposes a source label and a date-only sibling span.
        # Do not infer publication from years/dates in the economic narrative.
        if (re.fullmatch(r"20\d{2}[-/年]\d{1,2}[-/月]\d{1,2}日?", text)
            and len(parent_text) < 240 and re.search(r"来源[:：]|发布时间|发布日期", parent_text)):
            return text
    return None


def _read_material(row, *, deadline):
    """Read trusted report text; source failures remain visible to the caller."""
    import requests
    url = row["url"]
    remaining = deadline-time.monotonic()
    if remaining <= 0:
        raise TimeoutError("industry material deadline exceeded")
    with requests.get(url, timeout=min(6, remaining), stream=True, allow_redirects=False) as response:
        # Search may return a publisher redirect. Do not follow to an unknown host.
        response.raise_for_status()
        if response.status_code != 200:
            raise ValueError("industry material redirect unsupported")
        chunks, size = [], 0
        for chunk in response.iter_content(65536):
            if time.monotonic() >= deadline:
                raise TimeoutError("industry material deadline exceeded")
            size += len(chunk)
            if size > 8*1024*1024:
                raise ValueError("industry material exceeds byte limit")
            chunks.append(chunk)
        content = b"".join(chunks)
    if content.startswith(b"%PDF"):
        from pypdf import PdfReader
        reader = PdfReader(BytesIO(content), strict=False)
        pages = []
        for index, page in enumerate(reader.pages[:100]):
            if time.monotonic() >= deadline:
                if not pages:
                    raise TimeoutError("industry material deadline exceeded")
                break
            lines = (page.extract_text() or "").splitlines()
            if lines and lines[0].strip() == str(index+1):
                lines.pop(0)
            if lines and lines[-1].strip() == str(index+1):
                lines.pop()
            pages.append(re.sub(r"\s*\n\s*", " ", "\n".join(lines)))
        row["document_pages_read"] = len(pages)
        row["document_pages_total"] = len(reader.pages)
        row["document_text_truncated"] = len(pages) < len(reader.pages)
        return _normalize_text(" ".join(pages))
    from bs4 import BeautifulSoup
    soup = BeautifulSoup(content, "html.parser")
    if published := _publisher_date(soup):
        row["published_at"] = published
    for tag in soup(["script", "style", "nav", "footer"]):
        tag.decompose()
    return soup.get_text(" ", strip=True)


def _read_candidates(rows, industry, target, *, fields, deadline, read, max_documents=4):
    trace, materials, values = [], [], {}
    unique = {row.get("url"): deepcopy(row) for row in rows if _trusted(str(row.get("url") or ""))}
    def rank(row):
        candidates = extract_values(_normalize_text(str(row.get("body") or "")), industry, target=target)
        eligible = set(candidates) & set(fields)
        period = max((candidates[field]["metric_period"] or 0 for field in eligible), default=0)
        association = (urlsplit(row["url"]).hostname or "").endswith(("semi.org", "semi.org.cn"))
        return len(eligible), period, association, _published(row) or date.min
    ordered = sorted(unique.values(), key=rank, reverse=True)
    for row in ordered[:max_documents]:
        published = _published(row)
        if published and published > target:
            trace.append({"provider_id": "industry_material", "url": row["url"], "status": "rejected", "reason": "published_after_target"})
            continue
        text = str(row.get("body") or "")
        extracted = extract_values(text, industry, target=target)
        scope = "catalog_excerpt" if row.get("announcement_id") else "search_excerpt"
        scopes = {field: scope for field in extracted}
        # Read an announcement when budget permits, retaining a dated catalog
        # excerpt if the attachment itself cannot be downloaded or parsed.
        if not published or not set(fields) <= set(extracted) or row.get("announcement_id"):
            try:
                text = read(row, deadline=deadline)
                published = _published(row)
                for field, candidate in extract_values(text, industry, target=target).items():
                    if field not in extracted or (candidate["metric_period"] or 0) >= (extracted[field]["metric_period"] or 0):
                        extracted[field] = candidate
                        scopes[field] = "document_text"
            except (*RESPONSE_ERRORS, ParserRejectedMarkup, PyPdfError, DependencyError) as exc:
                record_source_failure("industry.material", exc)
                trace.append({"provider_id": "industry_material", "url": row["url"],
                              "status": "provider_unavailable", "error_type": type(exc).__name__})
                if not published or not extracted:
                    continue
        if published is None or published > target:
            trace.append({"provider_id": "industry_material", "url": row["url"], "status": "rejected",
                          "reason": "publication_date_unverified" if published is None else "published_after_target"})
            continue
        for field, extracted_value in extracted.items():
            if field not in fields:
                continue
            evidence = {**extracted_value, "url": row["url"], "title": row.get("title"),
                        "published_at": published.isoformat(), "industry": industry,
                        "provider_id": row.get("provider_id") or "industry_material_search", "material_scope": scopes[field]}
            for key in ("announcement_id", "security_code", "issuer", "catalog_url", "catalog_query",
                        "catalog_page", "catalog_receipt_sha256", "document_pages_read",
                        "document_pages_total", "document_text_truncated"):
                if key in row:
                    evidence[key] = row[key]
            old = values.get(field)
            if old is None or (evidence["metric_period"] or 0, published.isoformat()) > (
                old["metric_period"] or 0, old["published_at"]):
                values[field] = evidence
            materials.append({"field": field, **evidence})
        trace.append({"provider_id": "industry_material", "url": row["url"],
                      "status": "available" if extracted else "no_matching_field", "fields": list(extracted)})
        if (set(fields) <= set(values) and all((values[field]["metric_period"] or 0) >= target.year for field in fields)) or time.monotonic() >= deadline:
            break
    return values, materials, trace


def _search_announcements(industry, target, *, fields, deadline):
    from .cninfo_notice_adapter import CninfoNoticeAdapter
    adapter = CninfoNoticeAdapter()
    keywords = {"growth": ["增速"], "tam": ["市场规模"],
                "penetration": ["国产化率", "渗透率"] if "半导体设备" in industry else ["渗透率", "国产化率"]}
    # Fulltext search uses its own keyword syntax, not DDGS site operators.
    # Topic discovery followed by an industry filter also finds disclosures
    # whose titles name only the issuer, without hardcoding that issuer.
    def query(field):
        rows, trace = [], []
        for keyword in keywords[field]:
            payload = adapter.search_public_documents(query=keyword, start_date=target-timedelta(days=365),
                end_date=target, deadline=deadline)
            trace.extend({**entry, "field": field} for entry in payload["source_trace"])
            relevant = [row for row in payload["results"] if any(
                alias.lower() in _normalize_text(str(row.get("body") or "") + " " + str(row.get("title") or "")).lower()
                for alias in _aliases(industry))]
            rows.extend(relevant)
            if any(field in extract_values(row["body"], industry, target=target) for row in relevant):
                break
            if time.monotonic() >= deadline:
                break
        return rows, trace
    pool = ThreadPoolExecutor(max_workers=len(fields))
    futures = [(field, pool.submit(query, field)) for field in fields]
    done, _ = wait([future for _, future in futures], timeout=max(0, deadline-time.monotonic()))
    rows, trace = [], []
    for field, future in futures:
        if future in done:
            results, entries = future.result(); rows.extend(results); trace.extend(entries)
        else:
            trace.append({"provider_id": "cninfo_announcement_fulltext", "field": field, "status": "timeout"})
    pool.shutdown(wait=False, cancel_futures=True)
    return {"results": rows, "source_trace": trace}


def collect_materials(industry, target, *, deadline, search=None, read=None, notice_search=None):
    """DDGS -> CNInfo for unresolved fields -> caller's marked native estimates."""
    search = search or UziWebSearchAdapter().search
    read = read or _read_material
    notice_search = notice_search or _search_announcements
    before = (target+timedelta(days=1)).isoformat()
    topics = {"growth": "全年 行业 增速 销售额 同比", "tam": "全年 全球 市场规模 行业销售额",
              "penetration": "行业 国产化率 渗透率"}
    rows, trace = [], []
    # Leave time for the next authorized source when DDGS has no usable hit.
    search_deadline = min(deadline, time.monotonic()+16)
    def query(field):
        query_text = f"(site:cninfo.com.cn OR site:semi.org OR site:semi.org.cn) {industry} {target.year} {topics[field]} before:{before}"
        try:
            payload = search(query=query_text, dimension="industry", trusted=False,
                             max_results=4, timeout_seconds=max(0, min(8, search_deadline-time.monotonic())))
            return payload.get("results") or [], {"provider_id": "industry_material_search", "field": field,
                "query": query_text, "status": "available" if payload.get("results") else "no_results", "count": payload.get("result_count", 0)}
        except Exception as exc:  # noqa: BLE001 - each concurrent DDGS task can receive arbitrary engine errors through the worker queue
            _LOGGER.error("industry.search failed type=%s count=%d", type(exc).__name__, next(_FAILURES))
            return [], {"provider_id": "industry_material_search", "field": field,
                "query": query_text, "status": "provider_unavailable", "error_type": type(exc).__name__}
    pool = ThreadPoolExecutor(max_workers=3)
    futures = [(field, pool.submit(query, field)) for field in FIELDS]
    done, _ = wait([future for _, future in futures], timeout=max(0, min(9, search_deadline-time.monotonic())))
    for field, future in futures:
        if future in done:
            results, entry = future.result(); rows.extend(results); trace.append(entry)
        else:
            trace.append({"provider_id": "industry_material_search", "field": field, "status": "timeout"})
    pool.shutdown(wait=False, cancel_futures=True)
    values, materials, entries = _read_candidates(rows, industry, target, fields=FIELDS,
        deadline=search_deadline, read=read)
    trace.extend(entries)
    unresolved = [field for field in FIELDS if field not in values]
    if unresolved:
        try:
            payload = notice_search(industry, target, fields=unresolved,
                                    deadline=min(deadline, time.monotonic()+12))
            trace.extend(payload.get("source_trace") or [])
            additions, documents, entries = _read_candidates(payload.get("results") or [], industry, target,
                fields=unresolved, deadline=deadline, read=read)
            values.update(additions); materials.extend(documents); trace.extend(entries)
        except RESPONSE_ERRORS as exc:
            record_source_failure("industry.cninfo", exc)
            trace.append({"provider_id": "cninfo_announcement_fulltext", "fields": unresolved,
                          "status": "provider_unavailable", "error_type": type(exc).__name__})
    return values, materials, trace


def complete_industry_result(result, *, as_of_date=None, deadline=None, collect=None):
    data = parse_record_field(result, "data")
    if data is None:
        return result
    industry = str(data.get("industry") or "").strip()
    if not industry:
        return result
    target = as_of_date or datetime.now(ZoneInfo("Asia/Shanghai")).date()
    if data.get("industry_evidence_policy") == {"version": POLICY_VERSION, "as_of_date": target.isoformat()}:
        return result
    from .uzi_request_timeout import remaining_request_budget
    remaining = remaining_request_budget()
    end = min(deadline or float("inf"), time.monotonic()+32,
              time.monotonic()+remaining-0.2 if remaining is not None else float("inf"))
    values, materials, trace = {}, [], []
    try:
        if end > time.monotonic():
            values, materials, trace = (collect or collect_materials)(industry, target, deadline=end)
        else:
            trace = [{"provider_id": "industry_material_search", "status": "timeout", "reason": "request_deadline_exhausted"}]
    except RESPONSE_ERRORS as exc:
        record_source_failure("industry.evidence", exc)
        trace = [{"provider_id": "industry_material_search", "status": "provider_unavailable", "error_type": type(exc).__name__}]
    updated = deepcopy(result); data = updated["data"]
    sources = updated.setdefault("field_sources", {})
    if isinstance(data.get("growth"), dict) and data["growth"].get("metric") == "industry_aggregate_net_profit_yoy":
        data["industry_profit_growth"] = data.pop("growth")
        for path in list(sources):
            if path == "growth" or path.startswith("growth."):
                sources["industry_profit_growth" + path[len("growth"):]] = sources.pop(path)
    estimates = native_estimate(industry)
    statuses = {}
    for field in FIELDS:
        original_source = sources.get(field)
        provider = original_source.get("provider", "") if isinstance(original_source, dict) else original_source or ""
        if (str(provider).startswith("tushare") and isinstance(data.get(field), (str, int, float))
            and data.get(field) not in (None, "", "—")
            and not (isinstance(original_source, dict) and original_source.get("hypothesis"))):
            statuses[field] = {"status": "provider_value", "provider": provider}
            continue
        for path in list(sources):
            if path == field or path.startswith(field + "."):
                sources.pop(path)
        evidence = values.get(field)
        if evidence:
            period = f"{evidence['metric_period']}年，" if evidence.get("metric_period") else ""
            label = "预测" if evidence["metric_status"] == "forecast" else "资料披露"
            scope = {"global": "全球，", "CN": "中国，"}.get(evidence.get("geography"), "")
            basis = "季度，" if evidence.get("period_basis") == "quarter" else "CAGR，" if evidence.get("period_basis") == "CAGR" else ""
            data[field] = f"{evidence['value']}（{scope}{period}{basis}{label}）"
            statuses[field] = {"status": "evidenced", **evidence}
            sources[field] = {"provider": evidence.get("provider_id", "industry_material_search"), "origin": "derived",
                              "method": "industry_material_numeric_extraction", "hypothesis": False,
                              "source_fields": ["industry_materials.*.excerpt"], **evidence}
        else:
            value = estimates.get(field)
            usable = value not in (None, "", "—")
            data[field] = f"{value}（原生估计，无日期证据）" if usable else None
            reason = "no_eligible_material_value"
            field_trace = [row for row in trace if row.get("field") in (None, field)
                           and (not row.get("fields") or field in row["fields"])]
            if field_trace and all(row.get("status") in {"timeout", "provider_unavailable"} for row in field_trace):
                reason = "material_acquisition_failed"
            statuses[field] = {"status": "estimated" if usable else "missing", "reason": reason,
                               "estimate_basis": "native_uzi.INDUSTRY_ESTIMATES", "publication_date": None}
            sources[field] = {"provider": "native_uzi_industry_estimates" if usable else "industry_material_search",
                              "origin": "derived", "hypothesis": bool(usable), "evidence_status": "insufficient",
                              "source_fields": ["industry"], **statuses[field]}
    data["industry_materials"] = materials
    data["industry_field_status"] = statuses
    data["industry_evidence_policy"] = {"version": POLICY_VERSION, "as_of_date": target.isoformat()}
    updated["_source_trace"] = list(updated.get("_source_trace") or []) + trace
    return updated
