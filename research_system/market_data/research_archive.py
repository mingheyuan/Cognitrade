"""Explicit research-source acquisition with immutable content and PIT proof.

Search results discover documents only. Their snippets, dates and URLs never
become historical evidence without validating the downloaded source document.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
from collections.abc import Callable, Iterable, Iterator, Mapping
from dataclasses import dataclass, field, replace
from datetime import UTC, date, datetime, timedelta
from io import BytesIO
from itertools import zip_longest
from pathlib import Path
from tempfile import NamedTemporaryFile
from threading import Lock
from time import monotonic
from typing import Any, Protocol, cast
from urllib.parse import urljoin, urlparse
from zoneinfo import ZoneInfo

import requests
from bs4 import BeautifulSoup, Tag
from pypdf import PdfReader
from pypdf.errors import PyPdfError

from research_system.adapters.vendors.uzi_web_search_adapter import (
    TRUSTED_DOMAINS_BY_DIM,
)
from research_system.common import timeutil
from research_system.common.records import parse_optional_record, parse_record
from research_system.market_data.contracts import EvidenceGrade, EvidenceInput
from research_system.market_data.models import MarketDataEvidence
from research_system.market_data.research_archive_text import (
    ResearchTextError,
    archive_text,
    extract_pdf_text,
)
from research_system.runtime.domain_packs.providers import Cancellation
from research_system.runtime.event_store import record_runtime_failure

parse_publication_time = timeutil.parse_publication_time

ARCHIVE_VERSION = "research-archive-v4-document-body"
RESEARCH_SOURCES = {
    "3_macro": ("stats.gov.cn", "pbc.gov.cn", "gov.cn"),
    "13_policy": ("gov.cn", "pbc.gov.cn", "miit.gov.cn"),
    "7_industry": ("stats.gov.cn", "miit.gov.cn", "cninfo.com.cn", "gov.cn"),
    "15_events": ("cninfo.com.cn",),
    "8_materials": ("shfe.com.cn", "dce.com.cn", "czce.com.cn", "cninfo.com.cn"),
    "9_futures": ("shfe.com.cn", "dce.com.cn", "czce.com.cn", "cninfo.com.cn"),
    "6_research": ("data.eastmoney.com", "pdf.dfcfw.com"),
}
# The original-body archive must not discard sources already supported by the
# existing UZI search adapter. These are public document hosts, not permission
# to enable browser/login sources; their switches remain with that adapter.
RESEARCH_SOURCES = {
    dimension: tuple(dict.fromkeys((*roots, *TRUSTED_DOMAINS_BY_DIM.get(dimension.split("_", 1)[1], ()))))
    for dimension, roots in RESEARCH_SOURCES.items()
}
_KEYWORDS = {
    "3_macro": "经济 利率 货币政策 数据发布",
    "13_policy": "政策 通知 公告",
    "7_industry": "行业 年度报告 经营情况",
    "15_events": "公告 合同 业绩 回购",
    "8_materials": "原材料 成本 年度报告 ESG",
    "9_futures": "期货 套期保值 衍生品 年度报告",
    "6_research": "研究报告 评级",
}
_MAX_BYTES = 12 * 1024 * 1024
_RESEARCH_CANDIDATE_LIMIT = 12
_RELEVANCE_TERMS = {
    "3_macro": ("经济", "GDP", "CPI", "PMI", "货币", "利率", "通胀", "信贷"),
    "13_policy": ("政策", "通知", "办法", "意见", "规定", "规划", "公告"),
    "7_industry": ("行业", "市场规模", "竞争", "经营情况", "主营业务", "年度报告"),
    "15_events": (
        "公告",
        "合同",
        "业绩",
        "回购",
        "增持",
        "减持",
        "重大事项",
        "年度报告",
    ),
    "8_materials": ("原材料", "现货", "仓单", "库存", "交割", "供需", "商品", "营业成本", "材料成本", "采购", "晶圆", "封装测试"),
    "9_futures": ("期货", "期权", "合约", "仓单", "交割", "结算", "套期保值", "套保", "衍生品", "对冲"),
    "6_research": ("研究报告", "证券研究", "投资评级", "盈利预测", "评级", "估值"),
}


class ArchiveEvidenceError(ValueError):
    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code


class _ArchiveBodyUnusable(ArchiveEvidenceError):
    """Only bounded statistics and fixed reasons; never retain the response/body."""

    def __init__(self, *, response: _DocumentResponse, content: bytes, text: str, extraction: Mapping[str, Any], reasons: list[str]) -> None:
        super().__init__("archive_body_unusable", "未取得可引用原文正文")
        # External transports can serve a local document without HTTP headers.
        declared = str((getattr(response, "headers", None) or {}).get("Content-Type") or "")
        declared = declared.split(";", 1)[0].strip().lower()
        content_type = {
            "": "missing", "application/pdf": "pdf", "text/html": "html",
            "application/xhtml+xml": "html", "text/plain": "plain_text",
            "application/json": "json", "application/octet-stream": "binary",
        }.get(declared, "other")
        status = response.status_code
        is_pdf = content.startswith(b"%PDF")
        self.body_diagnostics = {
            "version": "archive-body-diagnostics-v1",
            "http_status": status if type(status) is int and 100 <= status <= 599 else None,
            "content_type_class": content_type,
            "response_bytes": len(content),
            "text_characters": len(text),
            "stripped_text_characters": len(text.strip()),
            "is_pdf": is_pdf,
            "extraction_branch": "pdf" if is_pdf else "html",
            "page_count": extraction.get("page_count") if is_pdf else None,
            "pages_processed": extraction.get("pages_processed") if is_pdf else None,
            "pages_without_text_count": len(extraction.get("pages_without_text", [])) if is_pdf else None,
            "rejection_reasons": list(reasons),
        }


@dataclass(frozen=True)
class ArchiveCandidate:
    url: str
    title: str = ""
    published_at: datetime | None = None
    publisher_document_id: str | None = None
    listing_url: str | None = None
    listing_hash: str | None = None
    immutable_attachment: bool = False
    security_code: str | None = None
    attachment_proof_basis: str | None = None


def fair_research_candidates(groups: list[list[ArchiveCandidate]]) -> list[ArchiveCandidate]:
    """Share the existing research budget across discovered source queues.

    These are only candidates. Each still passes the normal URL, document,
    relevance and PIT checks; a search snippet is never promoted to evidence.
    """
    selected, seen = [], set()
    for row in zip_longest(*groups):
        for candidate in row:
            if candidate is None or candidate.url in seen:
                continue
            seen.add(candidate.url)
            selected.append(candidate)
            if len(selected) == _RESEARCH_CANDIDATE_LIMIT:
                return selected
    return selected


class _ObservedEvidence(Protocol):
    @property
    def observed_at(self) -> datetime: ...


def _observed_publication(evidence: _ObservedEvidence) -> bool:
    kind: object
    metadata: object
    if isinstance(evidence, EvidenceInput):
        kind = evidence.source_kind
        metadata = evidence.metadata
    elif isinstance(evidence, MarketDataEvidence):
        kind = evidence.source_kind
        metadata = evidence.metadata_json
    else:
        # External projections can expose either raw input fields or the ORM column names.
        external = getattr(evidence, "metadata_json", None)
        if external is None:
            external = getattr(evidence, "metadata", None)
        kind = getattr(evidence, "source_kind", None)
        metadata = external
    # The JSON column also contains evidence saved before publication bounds were introduced.
    return (
        kind == "research_document"
        and isinstance(metadata, dict)
        and metadata.get("publication_time_basis") == "observed_upper_bound"
    )


def research_publication_projection(evidence: _ObservedEvidence) -> dict[str, str | None]:
    """Disclose new observed-only records without relabelling old evidence.

    Storage keeps its non-null conservative PIT bound for compatibility.
    Reports and evidence details instead expose an unknown publisher release
    date plus the actual observation bound. Existing inputs stay byte-identical.
    """
    if not _observed_publication(evidence):
        return {}
    observed = evidence.observed_at
    if observed.tzinfo is None:
        observed = observed.replace(tzinfo=UTC)
    return {
        "published_at": None,
        "publisher_published_at": None,
        "visible_by": observed.astimezone(UTC).isoformat(),
        "publication_time_basis": "observed_upper_bound",
        "publication_time_note": "首次发布日期未知；visible_by 仅表示本系统实际观察到正文的时间，不得当作发布日或更早可见证明。",
    }


class ResearchDocumentStore:
    def __init__(self, root: Path):
        self.root = Path(root)

    def put(self, content: bytes, *, suffix: str) -> tuple[str, str]:
        digest = hashlib.sha256(content).hexdigest()
        directory = self.root / digest[:2]
        directory.mkdir(parents=True, exist_ok=True)
        destination = directory / f"{digest}.{suffix}"
        if destination.exists():
            if hashlib.sha256(destination.read_bytes()).hexdigest() != digest:
                raise ArchiveEvidenceError(
                    "archive_content_corrupt", "已归档文档内容 hash 不匹配"
                )
        else:
            with NamedTemporaryFile(dir=directory, delete=False) as temporary:
                temporary.write(content)
                temporary.flush()
                os.fsync(temporary.fileno())
                temporary_path = Path(temporary.name)
            os.replace(temporary_path, destination)
        return digest, str(destination.resolve())

    def _url_index_path(self, url: str) -> Path:
        digest = hashlib.sha256(str(url).strip().encode("utf-8")).hexdigest()
        return self.root / "_url_index" / digest[:2] / f"{digest}.json"

    def lookup_immutable_url(self, url: str) -> dict[str, object] | None:
        path = self._url_index_path(url)
        if not path.exists():
            return None
        try:
            data = parse_optional_record(json.loads(path.read_text(encoding="utf-8")))
        except (OSError, ValueError) as exc:
            # An unreadable URL index cannot prove an immutable source match.
            record_runtime_failure("archive.url_index", exc)
            return None
        if data is None or data.get("publication_time_basis") == "observed_upper_bound":
            return None
        return data

    def index_immutable_url(self, *, url: str, record: dict[str, Any]) -> None:
        if (
            record.get("publication_time_basis") == "observed_upper_bound"
            or not record.get("publisher_published_at")
            or record.get("version_proven") is not True
        ):
            return
        path = self._url_index_path(url)
        path.parent.mkdir(parents=True, exist_ok=True)
        with NamedTemporaryFile(
            dir=path.parent, delete=False, mode="w", encoding="utf-8"
        ) as temporary:
            json.dump(record, temporary, ensure_ascii=False, sort_keys=True)
            temporary.flush()
            os.fsync(temporary.fileno())
            temporary_path = Path(temporary.name)
        os.replace(temporary_path, path)


def _html_document_body(soup: BeautifulSoup, url: str) -> tuple[Tag | None, str]:
    """Select one document, shared by text and attachment extraction.

    Publisher-specific markup is scoped to its verified host, not a general
    license to treat every similarly named navigation container as an article.
    Never rewrite stored HTML or infer publication/version from this selection.
    """
    for node in soup(["script", "style", "nav", "header", "footer"]):
        node.decompose()
    parsed = urlparse(url)
    if (parsed.hostname == "paper.cnstock.com"
            and re.search(r"/content_\d+\.htm$", parsed.path)):
        articles = soup.select(".article-content")
        if len(articles) == 1:
            return articles[0], "paper.cnstock.com:.article-content"
    for selector in ("article", '[itemprop~="articleBody"]', "main"):
        nodes = soup.select(selector)
        if len(nodes) == 1:
            return nodes[0], selector
    main = soup.find(id=re.compile(r"(content|zoom|UCAP-CONTENT)$", re.IGNORECASE))
    if main is not None:
        return main, "legacy_document_id"
    return soup.body, "body_fallback"


@dataclass
class _DocumentSearch:
    dimension: str
    symbol: str
    subject: str
    cutoff_at: datetime
    subject_terms: tuple[str, ...]
    cancellation: Cancellation | None
    deadline: float
    requested_urls: list[str] | None
    attempts: list[dict[str, object]] = field(init=False, default_factory=list)
    groups: list[list[ArchiveCandidate]] = field(init=False, default_factory=list)
    evidence: list[EvidenceInput] = field(init=False, default_factory=list)
    linked: dict[str, list[ArchiveCandidate]] = field(init=False, default_factory=dict)

    def stopped(self) -> bool:
        return (self.cancellation is not None and self.cancellation.is_set()) or monotonic() >= self.deadline

    def parse_requested_urls(self) -> None:
        if not self.requested_urls:
            return
        from research_system.market_data.research_requests import (
            ResearchDocumentRequest,
        )

        if len(self.requested_urls) > _RESEARCH_CANDIDATE_LIMIT:
            raise ArchiveEvidenceError("archive_candidate_limit", "定向原文请求超过上限")
        self.requested_urls = list(dict.fromkeys(
            ResearchDocumentRequest(dimension=self.dimension, url=url).url
            for url in self.requested_urls
        ))

    def selected(self) -> list[ArchiveCandidate]:
        if self.requested_urls:
            # A URL alone cannot establish publication time. Preserve the exact publisher match.
            discovered = {row.url: row for group in self.groups for row in group}
            return [discovered.get(url, ArchiveCandidate(url=url)) for url in self.requested_urls]
        if len(self.groups) > 1:
            return fair_research_candidates(self.groups)
        return self.groups[0] if self.groups else []

    def with_attachments(self, rows: list[ArchiveCandidate]) -> Iterator[ArchiveCandidate]:
        for candidate in rows[:12]:
            yield candidate
            # Only a publisher page already verified by archive() can prove its attachments.
            if not self.requested_urls:
                yield from self.linked.pop(candidate.url, [])[:2]

    def inventory(self) -> dict[str, object]:
        ready = bool(self.evidence)
        if self.requested_urls:
            archived = {attempt.get("url") for attempt in self.attempts
                        if attempt.get("status") in {"archived", "reused_content"}}
            ready = set(self.requested_urls).issubset(archived)
        return {
            "evidence": self.evidence,
            "attempts": self.attempts,
            # Availability describes the document inventory, never completion of an agent finding.
            "status": "ready" if ready else "evidence_gap",
            **({"requested_urls": self.requested_urls} if self.requested_urls else {}),
            "document_inventory": {
                "status": "available" if self.evidence else "missing",
                "document_count": len(self.evidence),
            },
            "research_completion": "not_assessed",
            "raw_enrichment": "not_run",
            "unrecoverable": False,
        }



@dataclass(frozen=True)
class _CachedAttachment:
    published: datetime
    modified_at: str | None
    digest: str
    content_ref: Path
    text_binding: dict[str, object]
    full_text: str

    @classmethod
    def parse_index(cls, cached: Mapping[str, object], cutoff_at: datetime) -> _CachedAttachment | None:
        pub_raw = str(cached.get("publisher_published_at") or "").strip()
        if not pub_raw:
            return None
        try:
            published = datetime.fromisoformat(pub_raw)
            if published.tzinfo is None:
                published = published.replace(tzinfo=UTC)
            if published > cutoff_at:
                return None
            mod_raw = str(cached.get("publisher_modified_at") or "").strip()
            if mod_raw:
                modified = datetime.fromisoformat(mod_raw)
                if modified.tzinfo is None:
                    modified = modified.replace(tzinfo=UTC)
                if modified > cutoff_at:
                    return None
        except ValueError as exc:
            # A malformed index timestamp cannot establish historical availability.
            record_runtime_failure("archive.cached_time", exc)
            return None
        digest = str(cached.get("content_hash") or "").strip()
        content_ref = Path(str(cached.get("content_ref") or ""))
        if _verified_cache_bytes(content_ref, digest) is None:
            return None
        text_binding = parse_optional_record(cached.get("text_extraction"))
        if text_binding is None:
            return None
        text_ref = Path(str(text_binding.get("text_content_ref") or ""))
        text_hash = str(text_binding.get("text_content_hash") or "")
        body = _verified_cache_bytes(text_ref, text_hash)
        if body is None:
            return None
        try:
            full_text = body.decode("utf-8")
        except UnicodeDecodeError as exc:
            # Reuse requires a readable extraction, even when its digest matches.
            record_runtime_failure("archive.cached_text", exc)
            return None
        return cls(published, mod_raw or None, digest, content_ref, text_binding, full_text)


def _verified_cache_bytes(path: Path, digest: str) -> bytes | None:
    if not digest or not path.is_file():
        return None
    try:
        body = path.read_bytes()
    except OSError as exc:
        # A file can disappear after its index was read; normal acquisition still applies.
        record_runtime_failure("archive.cached_file", exc)
        return None
    return body if hashlib.sha256(body).hexdigest() == digest else None



class _DocumentResponse(Protocol):
    status_code: int
    def raise_for_status(self) -> None: ...
    def iter_content(self, chunk_size: int) -> Iterable[bytes]: ...
    def close(self) -> None: ...


def _read_response(response: _DocumentResponse, cancellation: Cancellation | None, deadline: float) -> bytes:
    chunks: list[bytes] = []
    size = 0
    try:
        response.raise_for_status()
        if 300 <= response.status_code < 400:
            raise ArchiveEvidenceError("archive_redirect_unverified", "原文重定向目标尚未核验")
        for chunk in response.iter_content(chunk_size=65536):
            if (cancellation is not None and cancellation.is_set()) or monotonic() >= deadline:
                raise ArchiveEvidenceError("archive_cancelled_or_deadline", "原文采集已取消或达到时限")
            size += len(chunk)
            if size > _MAX_BYTES:
                raise ArchiveEvidenceError("archive_document_too_large", "原文超过归档大小限制")
            chunks.append(chunk)
    finally:
        response.close()
    return b"".join(chunks)


@dataclass(frozen=True)
class _DocumentBody:
    candidate: ArchiveCandidate
    text: str
    extraction: dict[str, object]
    suffix: str
    mime: str
    published: datetime | None
    modified: datetime | None
    document_id: str | None
    version_proven: bool
    proof_basis: str

    @classmethod
    def from_pdf(
        cls, content: bytes, candidate: ArchiveCandidate, cancellation: Cancellation | None, deadline: float
    ) -> _DocumentBody:
        try:
            reader = PdfReader(BytesIO(content), strict=False)
            text, extraction = extract_pdf_text(reader, cancellation=cancellation, deadline=deadline)
        except ResearchTextError as exc:
            raise ArchiveEvidenceError(exc.code, exc.code) from None
        except (PyPdfError, OSError, ValueError, KeyError, IndexError, RecursionError):
            raise ArchiveEvidenceError("archive_text_extraction_failed", "archive_text_extraction_failed") from None
        version_proven = bool(
            candidate.immutable_attachment and candidate.publisher_document_id
            and candidate.listing_url and candidate.listing_hash and candidate.published_at is not None
        )
        return cls(
            candidate, text, extraction, "pdf", "application/pdf", candidate.published_at, None,
            candidate.publisher_document_id, version_proven,
            candidate.attachment_proof_basis or "publisher_document_id_and_dated_attachment",
        )

    @classmethod
    def from_html(cls, content: bytes, candidate: ArchiveCandidate, cutoff_at: datetime) -> _DocumentBody:
        soup = BeautifulSoup(content, "html.parser")
        main, selector = _html_document_body(soup, candidate.url)
        if main is not None and main.name != "article":
            links = main.find_all("a", href=True)
            if len(links) > 8:
                body_length = len(main.get_text(" ", strip=True))
                linked_length = sum(len(a.get_text(" ", strip=True)) for a in links)
                if linked_length > max(1, body_length) * 0.55:
                    raise ArchiveEvidenceError("archive_listing_not_document", "列表/导航页不能充当报告原文")
        meta = {
            str(row.get("name") or row.get("property") or "").lower(): str(row.get("content") or "")
            for row in soup.find_all("meta")
        }
        published = _metadata_time(meta, (
            "article:published_time", "pubdate", "publishdate", "publication_date", "firstpublishedtime",
        )) or candidate.published_at
        modified = _metadata_time(meta, (
            "article:modified_time", "lastmodifiedtime", "last-modified", "modified_date",
        ))
        document_id = meta.get("articleid") or meta.get("contentid") or meta.get("documentid") or candidate.publisher_document_id
        text = main.get_text(" ", strip=True) if main else ""
        extraction: dict[str, object] = {"extractor": "beautifulsoup", "page_count": None, "pages_processed": None,
                      "pages_without_text": [], "html_body_selector": selector}
        title = soup.title.get_text(strip=True) if soup.title else ""
        if not candidate.title and title:
            candidate = replace(candidate, title=title)
        # A date on a current URL alone does not identify the historical version.
        version_proven = bool(document_id and published and modified and modified <= cutoff_at)
        return cls(candidate, text, extraction, "html", "text/html", published, modified,
                   document_id, version_proven, "publisher_document_id_and_declared_version_time")

    def require_usable_body(self, response: _DocumentResponse, content: bytes) -> None:
        reasons = ["text_too_short"] if len(self.text.strip()) < 80 else []
        prefix = self.text[:500].lower()
        reasons.extend(
            reason for marker, reason in (
                ("access denied", "access_denied"), ("captcha", "captcha"),
                ("just a moment", "challenge"),
            ) if marker in prefix
        )
        if reasons:
            raise _ArchiveBodyUnusable(response=response, content=content, text=self.text,
                                       extraction=self.extraction, reasons=reasons)

    def publication(self, observed: datetime, cutoff_at: datetime) -> tuple[datetime, dict[str, object]]:
        if self.published is not None:
            return self.published, {}
        if observed > cutoff_at:
            raise ArchiveEvidenceError("archive_publication_unknown", "无法核验原文首次发布时间")
        # The non-null storage column records the upper bound while projections
        # disclose that the actual publisher release is unknown.
        return observed, {
            "publication_time_basis": "observed_upper_bound",
            "publisher_published_at": None,
            "visible_by": observed.isoformat(),
        }


class _DocumentTransport(Protocol):
    def get(self, url: str, **kwargs: Any) -> _DocumentResponse: ...


class _ListingResponse(Protocol):
    def raise_for_status(self) -> None: ...
    def json(self) -> Mapping[str, Any]: ...
    def close(self) -> None: ...


class _ListingTransport(Protocol):
    def get(self, url: str, **kwargs: Any) -> _ListingResponse: ...
    def post(self, url: str, **kwargs: Any) -> _ListingResponse: ...


class _OfficialSearch(Protocol):
    def __call__(
        self, *, query: str, dimension: str, max_results: int, trusted: bool
    ) -> Mapping[str, Any]: ...


class _BrowserDiscovery(Protocol):
    def collect_many(
        self, *, source_ids: tuple[str, ...], symbol: str, query: str
    ) -> Mapping[str, Any]: ...


class ResearchArchiveCollector:
    """Bounded public-source collector; transport/search are injectable in tests."""

    def __init__(
        self,
        *,
        store: ResearchDocumentStore,
        http: _DocumentTransport | None = None,
        search: _OfficialSearch | None = None,
        clock: Callable[[], datetime] | None = None,
        browser_adapter: _BrowserDiscovery | None = None,
    ) -> None:
        self.store = store
        self.http = http or requests.Session()
        self.search = search
        self.clock = clock or (lambda: datetime.now(UTC))
        self._cninfo_org_ids: dict[str, str] | None = None
        self.browser_adapter = browser_adapter
        self._official_search_lock = Lock()
        self._official_search_consecutive_failures = 0
        self._official_search_circuit_open = False
        self._macro_official_search_cache: dict[str, tuple[list[ArchiveCandidate], dict[str, object]]] = {}

    def collect(
        self,
        *,
        dimension: str,
        symbol: str,
        subject: str,
        cutoff_at: datetime,
        subject_terms: tuple[str, ...] = (),
        cancellation: Cancellation | None = None,
        limit: int = 2,
        requested_urls: list[str] | None = None,
    ) -> dict[str, Any]:
        """Acquire a bounded document inventory, not two native Agent findings.

        ``limit`` caps storage/work; it is not a minimum number of URLs. The
        subsequent explicit research Agent must bind distinct findings and
        propose raw revisions. This acquisition function does neither.
        ``subject_terms`` must come from the caller's cutoff-valid context.
        """
        if dimension not in RESEARCH_SOURCES:
            return {"evidence": [], "attempts": [], "status": "unsupported_source"}
        search = _DocumentSearch(dimension, symbol, subject, cutoff_at, subject_terms, cancellation,
                                 monotonic() + 120, requested_urls)
        search.parse_requested_urls()
        self._discover_documents(search)
        seen: set[str] = set()
        hashes: set[str | None] = set()
        for candidate in self._candidate_stream(search):
            if candidate.url in seen:
                continue
            seen.add(candidate.url)
            if search.stopped():
                break
            # Verified attachments consume the same total request budget.
            if dimension == "6_research" and len(seen) > _RESEARCH_CANDIDATE_LIMIT:
                break
            self._archive_candidate(search, candidate, hashes)
            if len(search.evidence) >= max(1, limit):
                break
        return search.inventory()

    def _discovery_sources(
        self, search: _DocumentSearch,
    ) -> Iterator[tuple[str, Callable[[], list[ArchiveCandidate]]]]:
        if search.dimension in {"7_industry", "15_events", "8_materials", "9_futures"}:
            yield "cninfo", lambda: self._cninfo_candidates(
                search.symbol, search.cutoff_at, dimension=search.dimension,
                cancellation=search.cancellation, deadline=search.deadline,
            )
        if search.dimension == "6_research":
            yield "eastmoney_research", lambda: self._research_candidates(search.symbol, search.cutoff_at)
        yield "official_archive_search", lambda: self._official_candidates(
            search.dimension, search.subject, search.cutoff_at, subject_terms=search.subject_terms
        )

    def _reuse_official_search(self, search: _DocumentSearch) -> bool:
        day = search.cutoff_at.date().isoformat() if search.dimension == "3_macro" else None
        with self._official_search_lock:
            if day is not None and day in self._macro_official_search_cache:
                cached_rows, cached_attempt = self._macro_official_search_cache[day]
                search.groups.append(list(cached_rows))
                search.attempts.append(dict(cached_attempt))
                return True
            if self._official_search_circuit_open:
                search.attempts.append({
                    "source": "official_archive_search", "stage": "discovery", "status": "skipped",
                    "reason": "official_search_circuit_open", "http_status": None, "retryable": True,
                })
                return True
        return False

    def _record_official_search(
        self, search: _DocumentSearch, rows: list[ArchiveCandidate], attempt: dict[str, object],
    ) -> None:
        with self._official_search_lock:
            if attempt["status"] == "completed":
                self._official_search_consecutive_failures = 0
            else:
                self._official_search_consecutive_failures += 1
                if self._official_search_consecutive_failures >= 3:
                    self._official_search_circuit_open = True
            if search.dimension == "3_macro":
                self._macro_official_search_cache[search.cutoff_at.date().isoformat()] = (
                    list(rows), dict(attempt),
                )

    def _discover_documents(self, search: _DocumentSearch) -> None:
        for source, discover in self._discovery_sources(search):
            if search.stopped():
                break
            official = source == "official_archive_search" and self.search is None
            if official and self._reuse_official_search(search):
                continue
            try:
                rows = discover()
                search.groups.append(rows)
                attempt: dict[str, object] = {
                    "source": source, "stage": "discovery", "status": "completed",
                    "candidate_count": len(rows),
                }
                search.attempts.append(attempt)
                if official:
                    self._record_official_search(search, rows, attempt)
            except Exception as exc:  # noqa: BLE001 - Each discovery source reports its own availability.
                record_runtime_failure("archive.discover", exc)
                attempt = {
                    "source": source, "stage": "discovery", "status": "failed",
                    **archive_error_details(exc), "retryable": True,
                }
                search.attempts.append(attempt)
                if official:
                    self._record_official_search(search, [], attempt)

    def _candidate_stream(self, search: _DocumentSearch) -> Iterator[ArchiveCandidate]:
        # HTTP sources must be exhausted before starting an optional browser.
        yield from search.with_attachments(search.selected())
        if self.browser_adapter is None or search.requested_urls or search.evidence or search.stopped():
            return
        try:
            rows, trace = self._browser_candidates(search.dimension, search.symbol, search.subject, self.browser_adapter)
            search.attempts.extend(trace)
            yield from search.with_attachments(rows)
        except Exception as exc:  # noqa: BLE001 - The optional browser is an isolated discovery source.
            record_runtime_failure("archive.browser", exc)
            search.attempts.append({
                "source": "controlled_browser", "stage": "discovery", "status": "failed",
                **archive_error_details(exc),
            })

    def _archive_candidate(
        self, search: _DocumentSearch, candidate: ArchiveCandidate, hashes: set[str | None]
    ) -> None:
        try:
            item = self.archive(
                candidate,
                dimension=search.dimension, cutoff_at=search.cutoff_at, symbol=search.symbol,
                subject=search.subject, subject_terms=search.subject_terms,
                cancellation=search.cancellation, deadline=search.deadline,
            )
            duplicate = item.content_hash in hashes
            if not duplicate:
                search.evidence.append(item)
                hashes.add(item.content_hash)
            search.linked[candidate.url] = self._article_attachments(item, search.dimension)
            search.attempts.append({
                "url": candidate.url, "stage": "document",
                "status": "reused_content" if duplicate else "archived", "content_hash": item.content_hash,
            })
        except Exception as exc:  # noqa: BLE001 - A rejected candidate must not prevent archiving other documents.
            record_runtime_failure("archive.document", exc)
            search.attempts.append({
                "url": urlparse(candidate.url)._replace(query="", fragment="").geturl()
                if isinstance(exc, _ArchiveBodyUnusable) else candidate.url,
                "stage": "document", "status": "rejected",
                **archive_error_details(exc), "retryable": not isinstance(exc, ArchiveEvidenceError),
            })


    def _try_reuse_immutable_url(
        self,
        *,
        candidate: ArchiveCandidate,
        dimension: str,
        cutoff_at: datetime,
        observed: datetime,
        symbol: str,
        subject: str,
        subject_terms: tuple[str, ...],
    ) -> EvidenceInput | None:
        cached = self.store.lookup_immutable_url(candidate.url)
        if (
            cached is None
            or candidate.immutable_attachment is not True
            or cached.get("immutable_attachment") is not True
            or cached.get("mime_type") != "application/pdf"
            or cached.get("version_proven") is not True
        ):
            return None
        entry = _CachedAttachment.parse_index(cached, cutoff_at)
        if entry is None:
            return None
        reuse_candidate = candidate if candidate.title else replace(candidate, title=str(cached.get("title") or ""))
        relevance = research_relevance_basis(
            entry.full_text,
            reuse_candidate,
            dimension=dimension,
            symbol=symbol,
            subject=subject,
            subject_terms=subject_terms,
        )
        reconstruction = observed > cutoff_at
        document_id = str(cached.get("publisher_document_id") or "")
        proof_basis = str(cached.get("proof_basis") or "publisher_document_id_and_dated_attachment")
        return EvidenceInput(
            provider=urlparse(candidate.url).hostname or "official_archive",
            source_url=candidate.url,
            source_kind="research_document",
            title=reuse_candidate.title[:512] or document_id,
            mime_type="application/pdf",
            content_hash=entry.digest,
            content_ref=str(entry.content_ref),
            inline_content=str(cached.get("inline_content") or ""),
            published_at=entry.published,
            observed_at=observed,
            grade=EvidenceGrade.B if reconstruction else EvidenceGrade.A,
            immutable_proof=True,
            metadata={
                "archive_version": ARCHIVE_VERSION,
                "text_extraction": dict(entry.text_binding),
                "dimension": dimension,
                "evidence_mode": "public_archive_reconstruction"
                if reconstruction
                else "contemporaneous_archive",
                "proof_basis": proof_basis if reconstruction else "captured_before_cutoff",
                "publisher_document_id": document_id,
                "listing_url": cached.get("listing_url") or candidate.listing_url,
                "listing_hash": cached.get("listing_hash") or candidate.listing_hash,
                "publisher_modified_at": entry.modified_at,
                "publisher_published_at": entry.published.isoformat(),
                "pre_download_reused": True,
                "field_paths": ["$research"],
                "purpose": "research_context",
                "research_completion": "not_assessed",
                "relevance": relevance,
            },
        )

    def archive(
        self,
        candidate: ArchiveCandidate,
        *,
        dimension: str,
        cutoff_at: datetime,
        symbol: str = "",
        subject: str = "",
        subject_terms: tuple[str, ...] = (),
        cancellation: Cancellation | None = None,
        deadline: float | None = None,
    ) -> EvidenceInput:
        observed = self.clock().astimezone(UTC)
        check_research_url(candidate.url, dimension)
        _check_document_url(candidate.url)
        reused = self._try_reuse_immutable_url(
            candidate=candidate,
            dimension=dimension,
            cutoff_at=cutoff_at,
            observed=observed,
            symbol=symbol,
            subject=subject,
            subject_terms=subject_terms,
        )
        if reused is not None:
            return reused
        deadline = min(deadline or float("inf"), monotonic() + 35)
        response = self.http.get(
            candidate.url, timeout=(10, 25), stream=True, allow_redirects=False
        )
        content = _read_response(response, cancellation, deadline)
        # Visibility requires the complete response, which can arrive after the cutoff.
        observed = self.clock().astimezone(UTC)
        body = (
            _DocumentBody.from_pdf(content, candidate, cancellation, deadline)
            if content.startswith(b"%PDF") else _DocumentBody.from_html(content, candidate, cutoff_at)
        )
        body.require_usable_body(response, content)
        published, publication_metadata = body.publication(observed, cutoff_at)
        relevance = research_relevance_basis(
            body.text, body.candidate, dimension=dimension, symbol=symbol, subject=subject,
            subject_terms=subject_terms,
        )
        if (
            published > cutoff_at
            or published > observed
            or (body.modified is not None and body.modified > cutoff_at)
        ):
            raise ArchiveEvidenceError("archive_after_cutoff", "原文或修订版本晚于目标截止时间")
        reconstruction = observed > cutoff_at
        if reconstruction and not body.version_proven:
            raise ArchiveEvidenceError(
                "historical_version_unproven", "仅有历史 URL/日期，无法证明当时正文版本"
            )
        return self._store_document(
            body, content, observed, published, publication_metadata, dimension, relevance, reconstruction
        )

    def _store_document(
        self, body: _DocumentBody, content: bytes, observed: datetime, published: datetime,
        publication_metadata: dict[str, object], dimension: str, relevance: dict[str, object],
        reconstruction: bool,
    ) -> EvidenceInput:
        candidate = body.candidate
        digest, ref = self.store.put(content, suffix=body.suffix)
        # A snapshot explicitly binds the immutable full text separately from the database excerpt.
        try:
            excerpt, text_binding = archive_text(
                self.store, body.text, source_hash=digest, extraction=body.extraction
            )
        except ResearchTextError as exc:
            raise ArchiveEvidenceError(exc.code, exc.code) from None
        if body.suffix == "pdf" and candidate.immutable_attachment is True and body.version_proven:
            published_utc = published if published.tzinfo else published.replace(tzinfo=UTC)
            self.store.index_immutable_url(
                url=candidate.url,
                record={
                    "url": candidate.url,
                    "title": candidate.title[:512] or body.document_id,
                    "mime_type": body.mime,
                    "immutable_attachment": True,
                    "content_hash": digest,
                    "content_ref": ref,
                    "inline_content": excerpt,
                    "text_extraction": text_binding,
                    "publisher_document_id": body.document_id,
                    "listing_url": candidate.listing_url,
                    "listing_hash": candidate.listing_hash,
                    "publisher_published_at": published_utc.isoformat(),
                    "publisher_modified_at": body.modified.isoformat() if body.modified else None,
                    "publication_time_basis": "publisher_published_at",
                    "proof_basis": body.proof_basis,
                    "version_proven": True,
                },
            )
        return EvidenceInput(
            provider=urlparse(candidate.url).hostname or "official_archive",
            source_url=candidate.url,
            source_kind="research_document",
            title=candidate.title[:512] or body.document_id,
            mime_type=body.mime,
            content_hash=digest,
            content_ref=ref,
            inline_content=excerpt,
            published_at=published,
            observed_at=observed,
            grade=EvidenceGrade.B if reconstruction else EvidenceGrade.A,
            immutable_proof=True,
            metadata={
                "archive_version": ARCHIVE_VERSION,
                "text_extraction": text_binding,
                "dimension": dimension,
                "evidence_mode": "public_archive_reconstruction"
                if reconstruction
                else "contemporaneous_archive",
                "proof_basis": body.proof_basis
                if reconstruction
                else "captured_before_cutoff",
                "publisher_document_id": body.document_id,
                "listing_url": candidate.listing_url,
                "listing_hash": candidate.listing_hash,
                "publisher_modified_at": body.modified.isoformat() if body.modified else None,
                "field_paths": ["$research"],
                "purpose": "research_context",
                "research_completion": "not_assessed",
                "relevance": relevance,
                **publication_metadata,
            },
        )

    def _article_attachments(
        self, document: EvidenceInput, dimension: str
    ) -> list[ArchiveCandidate]:
        """Discover an identified PDF through a validated publisher article.

        An arbitrary PDF URL/date is not proof. Require the archived article's
        identity/version and a same-publisher, non-mutable attachment identity;
        save the exact linking page hash with the PDF. Unknown/latest links are
        deliberately not promoted to historical originals.
        """
        metadata = document.metadata
        if (
            document.mime_type != "text/html"
            or not metadata.get("publisher_document_id")
            or not metadata.get("publisher_modified_at")
        ):
            return []
        # Both the verified cache and fresh archive bind the source URL and file path.
        source_url = cast(str, document.source_url)
        content = Path(cast(str, document.content_ref)).read_bytes()
        if hashlib.sha256(content).hexdigest() != document.content_hash:
            raise ArchiveEvidenceError("archive_content_corrupt", "已归档发布页 hash 不匹配")
        soup = BeautifulSoup(content, "html.parser")
        main, _body_selector = _html_document_body(soup, source_url)
        rows = []
        for anchor in main.find_all("a", href=True) if main else []:
            url = urljoin(source_url, cast(str, anchor["href"]))
            parsed = urlparse(url)
            if parsed.hostname != urlparse(source_url).hostname:
                continue
            # Timestamp/ID-named attachments on versioned publisher pages are
            # distinct objects; latest.pdf/report.pdf cannot carry that proof.
            identity = re.fullmatch(
                r"(?:P|W)?(\d{10,})\.pdf", Path(parsed.path).name, re.IGNORECASE
            )
            if not identity or parsed.query or parsed.fragment:
                continue
            try:
                check_research_url(url, dimension)
            except ArchiveEvidenceError as exc:
                # Only attachments on the publisher allowlist can establish version proof.
                record_runtime_failure("archive.attachment_url", exc)
                continue
            rows.append(
                ArchiveCandidate(
                    url=url,
                    title=anchor.get_text(" ", strip=True) or cast(str, document.title),
                    published_at=document.published_at,
                    publisher_document_id=identity.group(1),
                    listing_url=document.source_url,
                    listing_hash=document.content_hash,
                    immutable_attachment=True,
                    security_code=metadata.get("relevance", {}).get("security_code"),
                    attachment_proof_basis="publisher_versioned_article_and_identified_attachment",
                )
            )
        return rows

    def _cninfo_candidates(
        self, symbol: str, cutoff_at: datetime, *, dimension: str,
        cancellation: Cancellation | None = None, deadline: float | None = None,
    ) -> list[ArchiveCandidate]:
        code = "".join(c for c in symbol if c.isdigit())[-6:]
        end = cutoff_at.astimezone(ZoneInfo("Asia/Shanghai")).date()
        if self._cninfo_org_ids is None:
            # Local re-extraction calls archive() only. Discovery requires the listing API.
            identity_response = cast(_ListingTransport, self.http).get(
                "http://www.cninfo.com.cn/new/data/szse_stock.json", timeout=(10, 20)
            )
            identity_response.raise_for_status()
            self._cninfo_org_ids = {
                str(row["code"]): str(row["orgId"])
                for row in identity_response.json().get("stockList") or []
                if row.get("code") and row.get("orgId")
            }
            identity_response.close()
        org_id = self._cninfo_org_ids.get(code)
        if not org_id:
            raise ArchiveEvidenceError(
                "archive_security_identity_missing", "未找到该股票的巨潮公告主体 ID"
            )
        searches = (
            ("年度报告", "ESG", "社会责任")
            if dimension in {"8_materials", "9_futures"}
            else ("年度报告",) if dimension == "7_industry" else ("",)
        )
        rows: dict[str, ArchiveCandidate] = {}
        for keyword in searches:
            if (cancellation is not None and cancellation.is_set()) or (
                deadline is not None and monotonic() >= deadline
            ):
                break
            for candidate in self._cninfo_listing_candidates(
                code=code, org_id=org_id, end=end, cutoff_at=cutoff_at,
                dimension=dimension, keyword=keyword,
            ):
                rows.setdefault(candidate.url, candidate)
        return list(rows.values())

    def _cninfo_listing_candidates(
        self, *, code: str, org_id: str, end: date, cutoff_at: datetime,
        dimension: str, keyword: str,
    ) -> list[ArchiveCandidate]:
        """Keep the publisher's actual target-stock listing as attachment proof."""
        response = cast(_ListingTransport, self.http).post(
            "http://www.cninfo.com.cn/new/hisAnnouncement/query",
            data={
                "pageNum": 1,
                "pageSize": 30,
                "tabName": "fulltext",
                "column": "szse",
                "stock": f"{code},{org_id}",
                "searchkey": keyword,
                "seDate": f"{(end - timedelta(days=365)).isoformat()}~{end.isoformat()}",
            },
            timeout=(10, 20),
        )
        response.raise_for_status()
        payload = response.json()
        response.close()
        listing_hash = hashlib.sha256(
            json.dumps(payload, ensure_ascii=False, sort_keys=True).encode()
        ).hexdigest()
        self.store.put(
            json.dumps(payload, ensure_ascii=False, sort_keys=True).encode(),
            suffix="json",
        )
        rows = []
        for item in payload.get("announcements") or []:
            if (
                str(item.get("secCode") or "") != code
                or str(item.get("orgId") or "") != org_id
            ):
                continue
            stamp = item.get("announcementTime")
            path = str(item.get("adjunctUrl") or "")
            doc_id = str(item.get("announcementId") or "")
            if not stamp or not path.lower().endswith(".pdf") or not doc_id:
                continue
            published = datetime.fromtimestamp(float(stamp) / 1000, tz=UTC)
            title = str(item.get("announcementTitle") or "")
            if dimension in {"7_industry", "8_materials", "9_futures"} and not any(
                label in title
                for label in (
                    "年度报告", "半年度报告", "招股说明书", "ESG", "环境",
                    "社会责任", "可持续发展", "套期保值", "衍生品",
                )
            ):
                continue
            if published <= cutoff_at:
                rows.append(
                    ArchiveCandidate(
                        urljoin("http://static.cninfo.com.cn/", path),
                        title,
                        published,
                        doc_id,
                        "http://www.cninfo.com.cn/new/hisAnnouncement/query",
                        listing_hash,
                        True,
                        code,
                    )
                )
        return rows

    def _research_candidates(
        self, symbol: str, cutoff_at: datetime
    ) -> list[ArchiveCandidate]:
        # Use the same endpoint as the installed AkShare adapter, but preserve
        # infoCode and query the target period. The generic adapter discards
        # that ID and fetches its whole current list before applying head(50).
        code = "".join(c for c in symbol if c.isdigit())[-6:]
        end = cutoff_at.astimezone(ZoneInfo("Asia/Shanghai")).date()
        listing_url = "https://reportapi.eastmoney.com/report/list"
        response = cast(_ListingTransport, self.http).get(
            listing_url,
            params={
                "industryCode": "*",
                "industry": "*",
                "rating": "*",
                "ratingChange": "*",
                "beginTime": (end - timedelta(days=365)).isoformat(),
                "endTime": end.isoformat(),
                "pageSize": "50",
                "pageNo": "1",
                "qType": "0",
                "code": code,
            },
            timeout=(10, 20),
        )
        response.raise_for_status()
        payload = response.json()
        response.close()
        listing_hash, _ref = self.store.put(
            json.dumps(payload, ensure_ascii=False, sort_keys=True).encode(),
            suffix="json",
        )
        result = []
        for row in (payload.get("data") or [])[:50]:
            doc_id = str(row.get("infoCode") or "")
            published = parse_publication_time(row.get("publishDate"))
            if (
                not doc_id
                or not re.fullmatch(r"[A-Za-z0-9_-]+", doc_id)
                or not published
                or published > cutoff_at
            ):
                continue
            if str(row.get("stockCode") or "") != code:
                continue
            result.append(
                ArchiveCandidate(
                    f"https://pdf.dfcfw.com/pdf/H3_{doc_id}_1.pdf",
                    str(row.get("title") or ""),
                    published,
                    doc_id,
                    listing_url,
                    listing_hash,
                    True,
                    code,
                )
            )
        return result

    def _official_candidates(
        self, dimension: str, subject: str, cutoff_at: datetime,
        *, subject_terms: tuple[str, ...] = (),
    ) -> list[ArchiveCandidate]:
        domains = " OR ".join(
            f"site:{domain}" for domain in RESEARCH_SOURCES[dimension]
        )
        # Macro is market-wide; an individual ticker would hide valid releases.
        topic = "" if dimension == "3_macro" else " OR ".join(dict.fromkeys([subject, *subject_terms]))
        if topic:
            topic = f"({topic})"
        query = f"({domains}) {topic} {_KEYWORDS[dimension]} before:{(cutoff_at.date() + timedelta(days=1)).isoformat()}"
        if self.search is not None:
            payload = self.search(
                query=query,
                dimension=dimension.split("_", 1)[1],
                max_results=8,
                trusted=False,
            )
        else:
            # The general adapter abandons a daemon after its soft timeout.
            # This bounded acquisition stage must drain actual calls before
            # becoming terminal, so use the same client synchronously.
            from ddgs import DDGS

            with DDGS(timeout=8) as client:
                payload = {
                    "results": list(
                        client.text(
                            query, region="cn-zh", safesearch="off", max_results=8
                        )
                    )
                }
        candidates = []
        for row in payload.get("results") or []:
            url = str(row.get("url") or row.get("href") or "")
            try:
                check_research_url(url, dimension)
            except ArchiveEvidenceError as exc:
                # Search engines can return unrelated hosts even with a domain filter.
                record_runtime_failure("archive.search_url", exc)
                continue
            candidates.append(
                ArchiveCandidate(url=url, title=str(row.get("title") or ""))
            )
        return candidates

    def _browser_candidates(
        self, dimension: str, symbol: str, subject: str, browser: _BrowserDiscovery,
    ) -> tuple[list[ArchiveCandidate], list[dict[str, object]]]:
        """Reuse existing opt-in browser permissions for link discovery only.

        Its short page excerpts lack document-version proof. They never become
        evidence; selected links still pass the same original-body/PIT checks.
        """
        strategies = {
            "3_macro": ("stats_gov", "pbc_macro"),
            "13_policy": ("gov_policy", "miit_policy"),
            "7_industry": ("stats_gov", "miit_policy"),
            "15_events": ("cninfo",),
            "8_materials": ("shfe",),
            "9_futures": ("shfe",),
        }.get(dimension, ())
        if not strategies:
            return [], []
        output = browser.collect_many(
            source_ids=strategies, symbol=symbol, query=subject
        )
        candidates = []
        for item in parse_record(output.get("evidence")).values():
            for link in item.get("links") or []:
                url = str(link.get("url") or "")
                try:
                    check_research_url(url, dimension)
                    _check_document_url(url)
                except ArchiveEvidenceError as exc:
                    # Browser results can contain listing pages and links outside the requested scope.
                    record_runtime_failure("archive.browser_url", exc)
                    continue
                candidates.append(
                    ArchiveCandidate(url=url, title=str(link.get("text") or ""))
                )
        return candidates, [
            {**row, "stage": "browser_discovery"}
            for row in output.get("source_trace") or []
        ]


def _check_document_url(url: str) -> None:
    parsed = urlparse(url)
    route = (parsed.path + "#" + parsed.fragment).lower()
    # PBC publishes actual articles at /<long document ID>/index.html. This
    # only permits fetching the page; body, publication and PIT checks below
    # must still establish its identity. Ordinary /release/index.html stays a
    # listing and a date-shaped route alone never proves historical content.
    identified_article = bool(
        (parsed.hostname or "").endswith(".pbc.gov.cn")
        and re.search(r"/\d{10,}/index\.html$", parsed.path, re.IGNORECASE)
        and not parsed.fragment
    )
    if (
        parsed.path in {"", "/"}
        or parsed.path.endswith("/")
        or (not identified_article and re.search(
            r"(?:^|/)(?:index|list|search|apidoc|api-doc)(?:[./#?]|$)|#/apidoc", route
        ))
    ):
        raise ArchiveEvidenceError(
            "archive_listing_not_document", "首页、列表、搜索/API 文档页不是报告原文"
        )


def research_subject_term(value: Any) -> str | None:
    """Filter exact fallback labels, not real industries containing those words.

    Native fetchers substitute 综合 when company industry is missing. It is
    retained in raw snapshots, but is not evidence of a document's subject.
    """
    if not isinstance(value, str):
        return None
    term = value.strip()
    return term if term.casefold() not in {"", "综合", "未知", "unknown", "—"} else None


def research_relevance_basis(
    text: str, candidate: ArchiveCandidate, *, dimension: str, symbol: str, subject: str,
    subject_terms: tuple[str, ...] = (),
) -> dict[str, Any]:
    matched = [
        term for term in _RELEVANCE_TERMS[dimension] if term.lower() in text.lower()
    ]
    if not matched:
        raise ArchiveEvidenceError(
            "archive_dimension_unrelated", "原文正文没有该研究维度的相关事实主题"
        )
    code = "".join(c for c in symbol if c.isdigit())[-6:]
    terms = list(dict.fromkeys(
        term for value in [subject, *subject_terms]
        if (term := research_subject_term(value)) is not None
    ))
    matched_subjects = [term for term in terms if term in text]
    identity = None
    company_document = (urlparse(candidate.url).hostname or "").endswith(".cninfo.com.cn")
    if symbol and (dimension in {"6_research", "7_industry", "15_events"} or company_document):
        if candidate.security_code and candidate.security_code != code:
            raise ArchiveEvidenceError("archive_subject_unrelated", "发布机构声明的文档股票主体与目标不符")
        if candidate.security_code == code and candidate.listing_hash:
            identity = "publisher_listing_security_match"
        elif code and code in text:
            identity = "body_security_code_match"
        elif not company_document and matched_subjects:
            identity = "body_subject_match"
        else:
            raise ArchiveEvidenceError(
                "archive_subject_unrelated", "未能证明原文属于目标股票或其行业"
            )
    elif (subject or subject_terms) and dimension in {"13_policy", "8_materials", "9_futures"}:
        # A requested but unknown subject must not silently become unscoped.
        # Truly unscoped callers and market-wide macro keep their old rules.
        if not matched_subjects:
            raise ArchiveEvidenceError(
                "archive_subject_unrelated", "原文没有目标行业/原材料/合约的相关性依据"
            )
        identity = "body_subject_match"
    return {
        "dimension": dimension,
        "matched_body_terms": matched,
        "subject_basis": identity or "market_wide_macro",
        "subject": subject or None,
        "matched_subject_terms": matched_subjects,
        "security_code": candidate.security_code,
    }


def archive_error_details(exc: Exception) -> dict[str, Any]:
    if isinstance(exc, _ArchiveBodyUnusable):
        # This branch never serializes arbitrary exception text, headers or URL.
        return {
            "reason": "archive_body_unusable", "message": "未取得可引用原文正文",
            "http_status": exc.body_diagnostics["http_status"],
            "body_diagnostics": dict(exc.body_diagnostics),
        }
    message = " ".join(str(exc).split())
    message = re.sub(
        r"(?i)(api[_-]?key|token|authorization|cookie|password)(\s*[:=]\s*)[^\s,;]+",
        r"\1\2[redacted]",
        message,
    )
    if type(exc) is ArchiveEvidenceError or type(exc) is _ArchiveBodyUnusable:
        reason, status = exc.code, None
    else:
        # Third-party search and transport failures can supply a code or an HTTP response.
        reason = getattr(exc, "code", type(exc).__name__)
        status = getattr(getattr(exc, "response", None), "status_code", None)
    return {
        "reason": reason,
        "message": message[:320],
        "http_status": status,
    }


def check_research_url(url: str, dimension: str) -> None:
    parsed = urlparse(url)
    host = (parsed.hostname or "").lower()
    if (
        parsed.scheme not in {"http", "https"}
        or parsed.username
        or parsed.password
        or parsed.port not in {None, 80, 443}
    ):
        raise ArchiveEvidenceError(
            "archive_url_not_allowed", "原文地址不是已支持公开来源"
        )
    if not any(
        host == root or host.endswith("." + root)
        for root in RESEARCH_SOURCES.get(dimension, ())
    ):
        raise ArchiveEvidenceError(
            "archive_url_not_allowed", "原文不属于该维度支持的档案来源"
        )


def _metadata_time(metadata: dict[str, str], keys: tuple[str, ...]) -> datetime | None:
    return next(
        (parsed for key in keys if (parsed := parse_publication_time(metadata.get(key)))), None
    )
