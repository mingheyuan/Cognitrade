"""Replay the pinned macro main over bounded, already-validated PIT text.

Native source leaves and the historical clock are replaced in a fresh process.
The host adds growth_momentum summaries and reuses the pinned sentiment rule.
This is not a historical search-engine reconstruction. Native sentiment is a
heuristic output, never a verified fact. Empty-material neutral defaults are
replaced by the host's insufficient-evidence label and remain gaps.
"""

from __future__ import annotations

import importlib
import multiprocessing as mp
import os
import sys
from collections.abc import Callable, Mapping
from copy import deepcopy
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, timedelta
from hashlib import sha256
from pathlib import Path
from time import monotonic
from typing import Any, Protocol
from urllib.parse import urlsplit

from research_system.adapters.vendors.tushare_native_rules import (
    MACRO_GROWTH_QUERY,
    MACRO_GROWTH_TERMS,
    MACRO_GROWTH_VERSION,
    macro_evidence_status,
    macro_growth_provenance,
    macro_growth_signal,
    macro_growth_snippets,
)
from research_system.market_data.contracts import canonical_hash
from research_system.market_data.publication_dates import (
    Cancellation,
    PublicationClient,
    PublicationProof,
    parse_publication_proof,
)
from research_system.runtime.event_store import record_runtime_failure

VERSION = "uzi-pit-macro-archive-v2"
NATIVE_SOURCE_SHA256 = "213ed66a2141d7040c2e5157ab8d763f39d034124b877d3fd65e11eb2e82f55b"
NATIVE_SEARCH_SOURCE_SHA256 = "a541c5f93eb251417b3420eab128a63f1f5fc2d4368e40f362079e18f9809289"
SCRIPTS = Path(__file__).resolve().parents[2] / "domain_packs/finance_ashare/vendor/uzi_3_9_2/scripts"
ARCHIVE_BASIS = "bounded_pit_archive_search_not_historical_web_search"
SEARCH_VERSION = "uzi-historical-macro-search-v1"
# Transport contracts and disclosed retrieval terms only, not sentiment logic.
QUERIES = {
    "rate_cycle": "{year} 中国 利率 货币政策 降息 最新",
    "us_rate": "{year} 美联储 利率周期 最新",
    "fx_trend": "{year} 人民币 汇率 走势",
    "geo_risk": "{year} 中美关系 贸易 制裁 {industry}",
    "commodity": "{year} 大宗商品 周期 CRB指数",
    "industry_macro": "{year} {industry} 宏观 政策 利好 利空",
    "growth_momentum": MACRO_GROWTH_QUERY,
}
TRUSTED_KEYS = frozenset(("rate_cycle", "us_rate", "fx_trend", "growth_momentum"))
TRUSTED_DOMAINS = ("stats.gov.cn", "pbc.gov.cn", "safe.gov.cn", "gov.cn",
                   "chinamoney.com.cn", "chinabond.com.cn")
ARCHIVE_TERMS = {
    "rate_cycle": ("货币政策", "存款准备金", "贷款市场报价利率", "LPR"),
    "us_rate": ("美联储", "美国联邦储备", "联邦基金利率"),
    "fx_trend": ("人民币汇率", "人民币 汇率", "汇率"),
    "geo_risk": ("中美", "贸易摩擦", "贸易政策", "贸易限制", "贸易壁垒", "贸易战", "制裁", "出口管制", "地缘"),
    "commodity": ("大宗商品", "CRB", "大宗原料"),
    "industry_macro": ("宏观政策", "产业政策", "政策支持", "国家政策", "政策环境"),
    "growth_momentum": MACRO_GROWTH_TERMS,
}


def _native_topic_search(
    native_search: Any,
    query: str,
    *,
    trusted: bool,
    max_results: int,
) -> list[object]:
    """Keep native transport/filtering while isolating its truncated cache key.

    Native search_trusted prepends over 100 characters of site restrictions;
    search then truncates the query to 100 characters in its cache key. Without
    a full-query prefix, topics and historical dates share the same entry.
    """
    domains = native_search.trusted_domains_for("3_macro")[:6] if trusted else ()
    combined = (
        f"({' OR '.join(f'site:{domain}' for domain in domains)}) {query}"
        if domains
        else query
    )
    digest = sha256(combined.encode()).hexdigest()
    prefix = f"macro_topic_v1_{digest}"
    rows: list[object] = native_search.search(
        combined, max_results=max_results, cache_key_prefix=prefix
    )
    return rows


def verify_search_publication(
    http: PublicationClient,
    url: str,
    *,
    cutoff: datetime,
    lower: datetime,
    deadline_at: float,
    cancellation: Cancellation,
) -> PublicationProof:
    """Check publisher dates, without substituting article text for DDGS text.

    A search retrieved today is not a historical search-index replay. Keep its
    capture time and version uncertainty explicit even for an older article.
    """
    if not _url_ok(url):
        raise ValueError("invalid_source_url")
    remaining = deadline_at - monotonic()
    if remaining <= 0 or cancellation.is_set():
        raise TimeoutError("collection_stopped")
    response = http.get(
        url,
        timeout=(min(5, remaining), min(8, remaining)),
        stream=True,
        allow_redirects=False,
    )
    try:
        response.raise_for_status()
        if 300 <= response.status_code < 400:
            raise ValueError("source_redirect_unverified")
        chunks, size = [], 0
        for chunk in response.iter_content(chunk_size=65536):
            if monotonic() >= deadline_at or cancellation.is_set():
                raise TimeoutError("collection_stopped")
            size += len(chunk)
            if size > 2 * 1024 * 1024:
                raise ValueError("source_metadata_too_large")
            chunks.append(chunk)
        content = b"".join(chunks)
    finally:
        response.close()
    return parse_publication_proof(content, cutoff=cutoff, lower=lower)


def acquire_search_macro(
    *,
    symbol: str,
    basic: Mapping[str, object] | None,
    as_of_date: date | str,
    cutoff_at: datetime,
    workspace_root: str | Path,
    deadline_at: float,
    cancellation: Cancellation,
    search: _MacroSearch | None = None,
    http: PublicationClient | None = None,
) -> dict[str, object]:
    """Run the native topic/search lanes for historical collection as well.

    The original queries, trusted domains and three-result/200-character limits
    stay intact. Date predicates and publisher metadata constrain the material;
    they do not claim a historical version of today's search summaries.
    """
    import requests
    from domain_packs.finance_ashare.vendor.uzi_3_9_2.source_priority import _bounded_enrichment
    from research_system.adapters.vendors.tushare_native_rules import (
        native_macro_signals,
    )

    if (
        sha256((SCRIPTS / "fetch_macro.py").read_bytes()).hexdigest()
        != NATIVE_SOURCE_SHA256
    ):
        raise ValueError("native_macro_source_changed")
    if search is None:
        from domain_packs.finance_ashare.vendor.uzi_3_9_2.runtime import (
            Uzi392FetcherRuntime,
        )

        Uzi392FetcherRuntime(workspace_root=Path(workspace_root))
        native_search = importlib.import_module("lib.web_search")

        def search(query: str, *, trusted: bool, max_results: int) -> list[object]:
            return _native_topic_search(
                native_search, query, trusted=trusted, max_results=max_results
            )

    as_of = date.fromisoformat(str(as_of_date))
    industry = _parse_industry(basic)
    lower = cutoff_at - timedelta(days=365)
    session = None
    if http is None:
        session = requests.Session()
        http = session
        session.headers.update(
            {
                "User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36",
                "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8",
            }
        )
    try:
        topics = _MacroTopics(
            as_of,
            industry,
            cutoff_at,
            lower,
            deadline_at,
            cancellation,
            http,
            search,
            _bounded_enrichment,
        )
        topics.collect()
    finally:
        if session is not None:
            session.close()
    signals = native_macro_signals(topics.snippets, industry, as_of)
    return _assemble_search_result(symbol, topics, signals)


class _MacroSearch(Protocol):
    def __call__(
        self, query: str, *, trusted: bool, max_results: int
    ) -> list[object]: ...


class _BoundedSearch(Protocol):
    def __call__(
        self, read: Callable[[], dict[str, object]], *, timeout: float
    ) -> Mapping[str, Any]: ...


@dataclass
class _MacroTopics:
    day: date
    industry: str
    cutoff: datetime
    lower: datetime
    deadline: float
    cancellation: Cancellation
    http: PublicationClient
    search: _MacroSearch
    bounded: _BoundedSearch
    snippets: dict[str, list[dict[str, str]]] = field(default_factory=dict, init=False)
    trace: list[dict[str, object]] = field(default_factory=list, init=False)
    proofs: dict[str, dict[str, object]] = field(default_factory=dict, init=False)
    verified: dict[str, PublicationProof | Exception] = field(
        default_factory=dict, init=False
    )

    def collect(self) -> None:
        for key, template in QUERIES.items():
            if self.cancellation.is_set() or monotonic() >= self.deadline:
                break
            original = template.format(year=self.day.year, industry=self.industry)
            query = (
                f"{original} after:{(self.day - timedelta(days=365)).isoformat()} "
                f"before:{(self.day + timedelta(days=1)).isoformat()}"
            )
            rejections: list[dict[str, str]] = []
            attempt: dict[str, object] = {
                "source_id": "ddgs",
                "provider_id": SEARCH_VERSION,
                "topic": key,
                "original_query": original,
                "query": query,
                "publication_cutoff": self.cutoff.isoformat(),
                "cache_basis": "complete_query_sha256",
                "transport": "ddgs",
                "status": "no_data",
                "result_count": 0,
                "accepted_count": 0,
                "rejections": rejections,
            }
            self.trace.append(attempt)
            rows: list[dict[str, str]] = []
            try:
                trusted = key in TRUSTED_KEYS
                results = self._query(query, trusted)
                attempt["result_count"] = len(results)
                for item in results[:4]:
                    if self.cancellation.is_set() or monotonic() >= self.deadline:
                        break
                    if not isinstance(item, dict):
                        continue
                    if item.get("error"):
                        attempt.update(
                            status="provider_unavailable",
                            error_type="NativeSearchError",
                        )
                        continue
                    row = self._parse_snippet(item, trusted, rejections)
                    if row is not None:
                        rows.append(row)
                        digest = canonical_hash(row)
                        self.proofs[digest] = {
                            **row,
                            "content_hash": digest,
                            "observed_at": datetime.now(UTC).isoformat(),
                            "metadata": self.verified[row["url"]],
                        }
                        if len(rows) == 3:
                            break
                attempt["accepted_count"] = len(rows)
                if rows:
                    attempt["status"] = "available"
            except (
                OSError,
                RuntimeError,
                ValueError,
                TypeError,
                KeyError,
                ImportError,
            ) as exc:
                record_runtime_failure("macro.search", exc)
                attempt.update(
                    status="provider_unavailable", error_type=type(exc).__name__
                )
            self.snippets[key] = rows

    def _query(self, query: str, trusted: bool) -> list[object]:
        timeout = min(
            max(float(os.environ.get("UZI_DDG_TIMEOUT", "10")), 1),
            max(0, self.deadline - monotonic() - 0.2),
        )
        reply = self.bounded(
            lambda: {"rows": self.search(query, trusted=trusted, max_results=4)},
            timeout=timeout,
        )
        if reply.get("_timeout"):
            raise TimeoutError("native_search_timeout")
        if reply.get("error"):
            raise RuntimeError("native_search_failed")
        results: list[object] = reply["rows"]
        return results

    def _parse_snippet(
        self,
        item: Mapping[str, Any],
        trusted: bool,
        rejections: list[dict[str, str]],
    ) -> dict[str, str] | None:
        url = str(item.get("url") or item.get("href") or "")
        body = str(item.get("body") or item.get("snippet") or "")[:200]
        if not body.strip():
            return None
        try:
            if not _url_ok(url, trusted=trusted):
                raise ValueError("source_outside_native_scope")
        except ValueError as exc:
            rejections.append({"url": url, "reason": str(exc)})
            return None
        if url not in self.verified:
            try:
                self.verified[url] = verify_search_publication(
                    self.http,
                    url,
                    cutoff=self.cutoff,
                    lower=self.lower,
                    deadline_at=self.deadline,
                    cancellation=self.cancellation,
                )
            except Exception as exc:  # noqa: BLE001 - Publication metadata comes from independent external source URLs.
                record_runtime_failure("macro.verify_publication", exc)
                self.verified[url] = exc
        proof = self.verified[url]
        if isinstance(proof, Exception):
            reason = str(proof) if type(proof) is ValueError else type(proof).__name__
            rejections.append({"url": url, "reason": reason})
            return None
        return {
            "title": str(item.get("title") or "")[:80],
            "body": body,
            "url": url,
            "date": proof["published_at"],
        }


def _parse_industry(basic: Mapping[str, object] | None) -> str:
    industry = basic.get("industry") if basic else None
    return str(industry or "综合")


def _assemble_search_result(
    symbol: str, topics: _MacroTopics, signals: Mapping[str, object],
) -> dict[str, object]:
    snippets, trace, proofs = topics.snippets, topics.trace, topics.proofs
    source = {"provider_id": SEARCH_VERSION, "source_id": "ddgs", "vendor": "ddgs"}
    fields = {
        key: {
            "provider": SEARCH_VERSION,
            "origin": "derived",
            "source_interface": "native_ddgs_search",
            "source_fields": [
                f"web_search_snippets.{'industry_macro' if key == 'industry_macro_impact' else key}"
            ],
            "hypothesis": True,
            "historical_summary_version_proven": False,
        }
        for key in signals
    }
    if "growth_momentum" in fields:
        fields["growth_momentum"].update(
            macro_growth_provenance(source_interface="native_ddgs_search")
        )
    result = (
        {
            "ticker": symbol,
            "data": {
                **signals,
                "web_search_snippets": snippets,
                "year": topics.day.year,
                "industry": topics.industry,
            },
            "source": "web_search:ddgs + heuristic sentiment",
            "fallback": False,
            "_source": source,
            "_source_trace": trace,
            "field_sources": fields,
            "_pipeline": {"dim_key": "3_macro", "quality": "partial"},
        }
        if signals
        else None
    )
    result = macro_evidence_status(result)
    return {
        "version": SEARCH_VERSION,
        "result": result,
        "trace": trace,
        "evidence": list(proofs.values()),
        "status": "cancelled"
        if topics.cancellation.is_set()
        else "timed_out"
        if monotonic() >= topics.deadline
        else "completed",
        "historical_search_index_replayed": False,
        "historical_summary_version_proven": False,
    }


def _url_ok(url: str, *, trusted: bool = False) -> bool:
    parsed = urlsplit(str(url))
    host = (parsed.hostname or "").lower()
    return bool(
        parsed.scheme in {"https", "http"}
        and host
        and not parsed.username
        and not parsed.password
        and (
            not trusted
            or any(
                host == domain or host.endswith("." + domain)
                for domain in TRUSTED_DOMAINS
            )
        )
    )


def archive_recording(*, symbol, basic, documents, as_of_date):
    """Freeze exact contiguous excerpts, with no selection by sentiment words.

    The caller validates publication/version proof, original file hashes and
    same-symbol snapshot bindings. Trusted leaves retain the native six-domain
    search scope. Generic leaves may use the same stock's archived documents.
    Missing industry is the native caller's default, not a sector inference.
    """
    as_of = date.fromisoformat(str(as_of_date))
    basic, documents = deepcopy(basic), deepcopy(documents)
    industry = str(basic.get("industry") or "综合")
    resolved_industry = bool(basic.get("industry") and industry != "综合")
    seen_ids = set()
    for document in documents:
        text = document.get("inline_content") or ""
        if sha256(text.encode()).hexdigest() != document.get("text_hash"):
            raise ValueError("macro_archive_text_hash_mismatch")
        if not document.get("document_hash") or document.get("evidence_id") in seen_ids:
            raise ValueError("macro_archive_document_binding_invalid")
        if not document.get("evidence_id") or not _url_ok(document.get("url")):
            raise ValueError("macro_archive_document_binding_invalid")
        seen_ids.add(document["evidence_id"])
    queries = []
    for key, template in QUERIES.items():
        rows, seen = [], set()
        for document in sorted(documents, key=lambda row: (row["document_hash"], row["evidence_id"])):
            text = document["inline_content"]
            if not _url_ok(document["url"], trusted=key in TRUSTED_KEYS):
                continue
            if key == "industry_macro" and (not resolved_industry or industry not in text):
                continue
            positions = sorted({pos for term in ARCHIVE_TERMS[key] if (pos := text.find(term)) >= 0})
            for position in positions:
                # Native consumes body[:200]. Put the actual topic inside that
                # range, without reflowing, concatenating or paraphrasing text.
                boundaries = [text.rfind(mark, 0, position) + len(mark)
                              for mark in ("\n\n", "。", "！", "？") if text.rfind(mark, 0, position) >= 0]
                start = max([0, position - 80, *boundaries])
                endings = [end + len(mark) for mark in ("\n\n", "。", "！", "？")
                           if (end := text.find(mark, position)) >= 0]
                end = min([len(text), start + 200, *endings])
                body = text[start:end]
                if key == "fx_trend" and "人民币" not in body:
                    continue
                identity = (document["document_hash"], start, end)
                if any(digest == identity[0] and start < previous_end and end > previous_start
                       for digest, previous_start, previous_end in seen):
                    continue
                seen.add(identity)
                rows.append({"title": document.get("title") or "", "url": document["url"],
                    "body": body, "evidence_id": document["evidence_id"],
                    "document_hash": document["document_hash"], "text_hash": document["text_hash"],
                    "start": start, "end": end, "span_hash": sha256(body.encode()).hexdigest()})
                if len(rows) >= 4:
                    break
            if len(rows) >= 4:
                break
        queries.append({"key": key, "query": template.format(year=as_of.year, industry=industry),
                        "trusted": rows if key in TRUSTED_KEYS else [],
                        "untrusted": [] if key in TRUSTED_KEYS else rows})
    return {"version": VERSION, "basis": ARCHIVE_BASIS, "symbol": symbol, "basic": basic,
        "as_of_date": as_of.isoformat(), "industry": industry,
        "industry_origin": "pit_basic" if resolved_industry else "native_default_unresolved",
        "queries": queries,
        "corpus": [{key: doc[key] for key in ("evidence_id", "document_hash", "text_hash")}
                   for doc in sorted(documents, key=lambda row: row["evidence_id"])],
        "selection": {"method": "fixed_topic_terms_in_bounded_archived_paragraphs",
            "query_expansions": {key: list(terms) for key, terms in ARCHIVE_TERMS.items()},
            "trusted_domains": list(TRUSTED_DOMAINS), "maximum_results_per_query": 4,
            "native_consumed_results_per_query": 3, "maximum_excerpt_characters": 200,
            "span_policy": "contiguous_sentence_or_blank_line_bounded_window_preserving_pdf_line_wraps",
            "negative_search_coverage_proven": False, "complete_archive_coverage_claimed": False,
            "industry_group_requires_resolved_basic_industry_in_document": True}}


def _validate_recording(recording):
    as_of = date.fromisoformat(recording["as_of_date"])
    if recording["version"] != VERSION or recording["basis"] != ARCHIVE_BASIS:
        raise ValueError("macro_recording_version_mismatch")
    if recording["industry"] != str(recording["basic"].get("industry") or "综合"):
        raise ValueError("macro_industry_recording_mismatch")
    if [row["key"] for row in recording["queries"]] != list(QUERIES):
        raise ValueError("macro_query_recording_incomplete")
    corpus = {row["evidence_id"]: row for row in recording["corpus"]}
    if len(corpus) != len(recording["corpus"]):
        raise ValueError("macro_corpus_duplicate")
    for query in recording["queries"]:
        key = query["key"]
        if query["query"] != QUERIES[key].format(year=as_of.year, industry=recording["industry"]):
            raise ValueError("macro_query_recording_mismatch")
        leaf, other = ("trusted", "untrusted") if key in TRUSTED_KEYS else ("untrusted", "trusted")
        if query[other] or len(query[leaf]) > 4:
            raise ValueError("macro_leaf_recording_mismatch")
        for row in query[leaf]:
            doc = corpus.get(row["evidence_id"])
            if not doc or any(row[field] != doc[field] for field in ("document_hash", "text_hash")):
                raise ValueError("macro_leaf_corpus_mismatch")
            if not _url_ok(row["url"], trusted=key in TRUSTED_KEYS) or not isinstance(row["title"], str):
                raise ValueError("macro_leaf_source_invalid")
            if (row["end"] - row["start"] != len(row["body"]) or row["start"] < 0
                    or not 0 < len(row["body"]) <= 200
                    or sha256(row["body"].encode()).hexdigest() != row["span_hash"]):
                raise ValueError("macro_leaf_span_mismatch")


def _native_worker(connection, recording):
    events, calls, failures = [], [], []
    try:
        sys.dont_write_bytecode = True

        def audit(event, args):
            if event in {"socket.connect", "socket.getaddrinfo", "subprocess.Popen", "os.system"}:
                events.append(event)
                raise RuntimeError("native_macro_external_io_forbidden")

        sys.addaudithook(audit)
        source = SCRIPTS / "fetch_macro.py"
        source_hash = sha256(source.read_bytes()).hexdigest()
        if source_hash != NATIVE_SOURCE_SHA256:
            raise ValueError("native_macro_source_changed")
        if sha256((SCRIPTS / "lib/web_search.py").read_bytes()).hexdigest() != NATIVE_SEARCH_SOURCE_SHA256:
            raise ValueError("native_macro_search_source_changed")
        _validate_recording(recording)
        sys.path.insert(0, str(SCRIPTS))
        module = importlib.import_module("fetch_macro")
        if Path(module.__file__).resolve() != source.resolve():
            raise ValueError("native_macro_import_mismatch")
        from lib.web_search import trusted_domains_for
        if tuple(trusted_domains_for("3_macro")[:6]) != TRUSTED_DOMAINS:
            raise ValueError("native_macro_trusted_scope_changed")
        by_query = {row["query"]: row for row in recording["queries"]}

        def search(query, *, max_results, dim_key=None):
            row = by_query.get(query)
            leaf = "trusted" if dim_key is not None else "untrusted"
            if (max_results != 4 or (dim_key is not None and dim_key != "3_macro") or row is None
                    or ((row["key"] in TRUSTED_KEYS) != (leaf == "trusted"))):
                failures.append("native_macro_query_contract_changed")
                raise ValueError(failures[-1])
            calls.append({"leaf": leaf, "key": row["key"]})
            return deepcopy(row[leaf])

        as_of = date.fromisoformat(recording["as_of_date"])

        class HistoricalClock:
            @staticmethod
            def now():
                return datetime.combine(as_of, datetime.min.time())

        module.datetime = HistoricalClock
        module.search_trusted = search
        module.search = search
        native = module.main(recording["industry"])
        # The pinned main has six queries and no growth_momentum assignment.
        # The host adds one evidence group and reuses its nested keyword rule.
        growth_rows = macro_growth_snippets(search(
            MACRO_GROWTH_QUERY.format(year=as_of.year, industry=recording["industry"]),
            dim_key="3_macro", max_results=4))
        native["data"]["web_search_snippets"]["growth_momentum"] = growth_rows
        growth = macro_growth_signal(growth_rows)
        if growth is not None:
            native["data"]["growth_momentum"] = growth
            native["field_sources"] = {"growth_momentum": {
                "provider": VERSION,
                **macro_growth_provenance(source_interface=ARCHIVE_BASIS),
                "evidence_ids": sorted({row["evidence_id"] for row in growth_rows})}}
        if failures or calls != [{"leaf": "trusted" if key in TRUSTED_KEYS else "untrusted", "key": key}
                                 for key in QUERIES]:
            raise ValueError("native_macro_incomplete_execution")
        native = macro_evidence_status(native)
        snippets = native["data"]["web_search_snippets"]
        coverage = {key: {"status": "archive_evidence_present" if snippets[key] else "unassessed",
                          "evidence_count": len(snippets[key]), "verified_neutral_fact": False,
                          "factual_sentiment_verified": False} for key in QUERIES}
        result = {"status": "completed" if not events else "isolation_failed",
            "native_result": native, "coverage": coverage, "recording_hash": canonical_hash(recording),
            "native_output_hash": canonical_hash(native),
            "source_sha256": source_hash, "source_path": str(source), "actual_source": ARCHIVE_BASIS,
            "host_extensions": {"growth_momentum": MACRO_GROWTH_VERSION},
            "calls": calls, "isolation_events": events, "contract_failures": failures}
    except BaseException as exc:  # noqa: BLE001 - The isolated child process must report even a native exit to its parent.
        record_runtime_failure("macro.worker", exc)
        result = {"status": "isolation_failed" if events else "failed", "error_type": type(exc).__name__,
                  "isolation_events": events, "contract_failures": failures}
    try:
        connection.send(result)
    finally:
        connection.close()


def replay_macro(recording, *, deadline_at, cancellation=None):
    """Use the collection deadline; never return a late or cancelled result."""
    def stopped():
        if cancellation is not None and cancellation.is_set():
            return "cancelled"
        if monotonic() >= deadline_at:
            return "timed_out"
        return None

    if reason := stopped():
        return {"status": reason}
    context = mp.get_context("spawn")
    receiver, sender = context.Pipe(duplex=False)
    process = context.Process(target=_native_worker, args=(sender, deepcopy(recording)), name="uzi-pit-macro-replay")
    started = False
    try:
        process.start()
        started = True
        sender.close()
        while not (reason := stopped()):
            if receiver.poll(min(0.05, max(0, deadline_at - monotonic()))):
                try:
                    result = receiver.recv()
                except EOFError:
                    return {"status": "failed", "error_type": "WorkerExited"}
                return {"status": reason} if (reason := stopped()) else result
            if not process.is_alive():
                return {"status": "failed", "error_type": "WorkerExited"}
        return {"status": reason}
    finally:
        receiver.close()
        sender.close()
        if started:
            process.join(timeout=0.1)
            if process.is_alive():
                process.terminate()
                process.join(timeout=1)
            if process.is_alive():
                process.kill()
                process.join(timeout=1)
            process.close()
