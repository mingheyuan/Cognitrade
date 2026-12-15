"""Run the four native policy topics over publication-bounded search material."""

from __future__ import annotations

import logging
import os
import re
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, time, timedelta
from functools import partial
from importlib import import_module
from pathlib import Path
from threading import Event
from time import monotonic
from types import SimpleNamespace
from typing import Any, NotRequired, Protocol, TypedDict, cast

from research_system.adapters.vendors.tushare_native_rules import (
    compile_native_functions,
    trusted_snippet,
)
from research_system.adapters.vendors.unified_web_search import SEARCH_ERRORS
from research_system.adapters.vendors.uzi_request_timeout import (
    remaining_request_budget,
)
from research_system.market_data.publication_dates import (
    Cancellation,
    PublicationClient,
    PublicationProof,
)

_LOGGER = logging.getLogger(__name__)
VERSION = "native-policy-topics-pit-v1"
FIELDS = ("policy_dir", "subsidy", "monitoring", "anti_trust")


def collect_policy_search(
    *,
    industry: str,
    as_of_date: date | None,
    cutoff_at: datetime | None = None,
    workspace_root: str | Path,
    deadline_at: float | None = None,
    cancellation: Cancellation | None = None,
    search: _PolicySearch | None = None,
    http: PublicationClient | None = None,
) -> dict[str, object]:
    """Native main owns queries, sentiment and display limits. Host owns dates.

    Today's index cannot replay historical search results. Publisher dates
    bound admitted evidence and provenance records both remaining limitations.
    """
    import requests

    from research_system.market_data.contracts import cutoff_at_for_date
    from research_system.market_data.native_macro import verify_search_publication
    from research_system.runtime.domain_packs.finance import finance

    bounded_enrichment = finance.native_sources.bounded_enrichment

    target = as_of_date or datetime.now().astimezone().date()
    cutoff = cutoff_at or cutoff_at_for_date(target, "Asia/Shanghai")
    lower = cutoff_at_for_date(target - timedelta(days=365), "Asia/Shanghai")
    remaining = remaining_request_budget()
    deadline = min(
        deadline_at or monotonic() + 120,
        monotonic() + remaining - 0.5 if remaining is not None else float("inf"),
    )
    cancellation = cancellation or Event()
    if search is None:
        search = _configured_search(workspace_root)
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
    topics = _PolicyTopics(
        target,
        cutoff,
        lower,
        deadline,
        cancellation,
        search,
        http,
        bounded_enrichment,
        verify_search_publication,
    )
    try:
        result = topics.run_native(industry)
    finally:
        if session is not None:
            session.close()
    return topics.project(result)


class _PolicySearch(Protocol):
    def __call__(
        self, query: str, *, dim_key: str, max_results: int
    ) -> Sequence[object]: ...


class _BoundedRead(Protocol):
    def __call__(
        self, read: Callable[[], dict[str, object]], *, timeout: float
    ) -> Mapping[str, Any]: ...


class _VerifyPublication(Protocol):
    def __call__(
        self,
        http: PublicationClient,
        url: str,
        *,
        cutoff: datetime,
        lower: datetime,
        deadline_at: float,
        cancellation: Cancellation,
    ) -> PublicationProof: ...


def _configured_search(workspace_root: str | Path) -> _PolicySearch:
    from research_system.adapters.vendors.unified_web_search import (
        configured_compliant_providers,
    )

    if configured_compliant_providers():
        return _CompliantSearch(Path(workspace_root) / "cache" / "unified_search")

    from research_system.runtime.domain_packs.finance import finance

    Uzi392FetcherRuntime = finance.methodology.Uzi392FetcherRuntime

    Uzi392FetcherRuntime(workspace_root=Path(workspace_root))
    search: _PolicySearch = import_module("lib.web_search").search_trusted
    return search


@dataclass(frozen=True)
class _CompliantSearch:
    cache_dir: Path

    def __call__(
        self, query: str, *, dim_key: str, max_results: int
    ) -> Sequence[object]:
        from research_system.adapters.vendors.unified_web_search import (
            configured_compliant_providers,
            unified_search,
        )
        from research_system.adapters.vendors.uzi_web_search_adapter import (
            TRUSTED_DOMAINS_BY_DIM,
        )

        # Tavily and Exa accept the publisher date window outside the search text.
        after = re.search(r"after:(\d{4}-\d{2}-\d{2})", query)
        before = re.search(r"before:(\d{4}-\d{2}-\d{2})", query)
        query_text = re.sub(r"\s*(?:after|before):\d{4}-\d{2}-\d{2}", "", query).strip()
        read = partial(
            unified_search,
            query_text,
            domains=TRUSTED_DOMAINS_BY_DIM.get("policy", ()),
            start_date=after.group(1) if after else None,
            end_date=before.group(1) if before else None,
            max_results=max(int(max_results) * 2, 8),
            cache_dir=self.cache_dir,
            allow_ddgs_fallback=False,
        )
        reply = read()
        combined = list(reply["results"]) if reply["status"] == "ok" else []
        providers = [item[0] for item in configured_compliant_providers()]
        # Exa can provide independently verifiable publisher pages when TLS fails on a candidate.
        if "exa" in providers and reply.get("provider") != "exa":
            additional = read(prefer_provider="exa")
            if additional["status"] == "ok":
                _parse_additional_urls(combined, additional["results"])
        if not combined and reply["status"] in ("blocked", "rate_limited", "error"):
            return [{"error": f"{reply['provider']}:{reply['status']}"}]
        return combined


def _parse_additional_urls(
    combined: list[Mapping[str, object]],
    additional: Sequence[Mapping[str, object]],
) -> None:
    seen = {str(row.get("url") or "") for row in combined}
    for row in additional:
        url = str(row.get("url") or "")
        if url and url not in seen:
            seen.add(url)
            combined.append(row)


class _Attempt(TypedDict):
    source_id: str
    provider_id: str
    topic: str
    original_query: str
    query: str
    query_window: dict[str, str]
    publication_cutoff: str
    cache_basis: str
    status: str
    result_count: int
    accepted_count: int
    rejections: list[dict[str, str]]
    error_type: NotRequired[str]
    budget_exhausted: NotRequired[bool]


class _Summary(TypedDict):
    title: str
    body: str
    url: str
    date: str
    published_at: str
    publication_proof: PublicationProof
    observed_at: str


@dataclass
class _PolicyTopics:
    target: date
    cutoff: datetime
    lower: datetime
    deadline: float
    cancellation: Cancellation
    search: _PolicySearch
    http: PublicationClient
    bounded: _BoundedRead
    verify: _VerifyPublication
    trace: list[_Attempt] = field(default_factory=list, init=False)
    accepted: dict[str, list[_Summary]] = field(default_factory=dict, init=False)
    verified: dict[str, PublicationProof | Exception] = field(
        default_factory=dict, init=False
    )

    def run_native(self, industry: str) -> Mapping[str, Any]:
        namespace: dict[str, object] = {
            "datetime": SimpleNamespace(
                now=lambda: datetime.combine(self.target, time.min)
            ),
            "search_trusted": self.collect_topic,
            "_fetch_cfachina_titles": lambda **_: [],
        }
        exec(compile_native_functions("fetch_policy.py", ("main",)), namespace)
        main = cast(Callable[[str], Mapping[str, Any]], namespace["main"])
        return main(industry)

    def _search_window(self) -> dict[str, str]:
        return {
            "start": (self.target - timedelta(days=365)).isoformat(),
            "end": self.target.isoformat(),
        }

    def collect_topic(
        self, original_query: str, *, dim_key: str, max_results: int
    ) -> list[_Summary]:
        topic = FIELDS[len(self.trace)]
        window = self._search_window()
        query = f"{original_query} after:{window['start']} before:{(self.target + timedelta(days=1)).isoformat()}"
        attempt = _Attempt(
            source_id="ddgs",
            provider_id=VERSION,
            topic=topic,
            original_query=original_query,
            query=query,
            query_window=window,
            publication_cutoff=self.cutoff.isoformat(),
            cache_basis="complete_query_sha256",
            status="no_data",
            result_count=0,
            accepted_count=0,
            rejections=[],
        )
        self.trace.append(attempt)
        rows: list[_Summary] = []
        self.accepted[topic] = rows
        # A slow first topic must leave time for the three later topics.
        deadline = min(
            self.deadline,
            monotonic() + max(0, self.deadline - monotonic()) / (5 - len(self.trace)),
        )
        if self.cancellation.is_set() or deadline <= monotonic():
            attempt["status"] = (
                "cancelled" if self.cancellation.is_set() else "budget_exhausted"
            )
            return rows
        try:
            results = self._query(query, dim_key, max_results, deadline)
            attempt["result_count"] = len(results)
            for item in results:
                if len(rows) >= max_results:
                    break
                if self.cancellation.is_set() or monotonic() >= deadline:
                    attempt["budget_exhausted"] = True
                    break
                if isinstance(item, dict):
                    self._parse_candidate(item, attempt, rows, deadline)
            attempt["accepted_count"] = len(rows)
            if rows:
                attempt["status"] = "available"
            elif attempt.get("budget_exhausted"):
                attempt["status"] = "budget_exhausted"
        except SEARCH_ERRORS as exc:
            _LOGGER.warning("search.policy failed type=%s", type(exc).__name__)
            attempt["status"] = "provider_unavailable"
            attempt["error_type"] = type(exc).__name__
        return rows

    def _query(
        self, query: str, dim_key: str, limit: int, deadline: float
    ) -> Sequence[object]:
        timeout = min(
            max(float(os.environ.get("UZI_DDG_TIMEOUT", "10")), 1),
            max(0, deadline - monotonic() - 0.1),
        )
        reply = self.bounded(
            lambda: {"rows": self.search(query, dim_key=dim_key, max_results=limit)},
            timeout=timeout,
        )
        if reply.get("_timeout"):
            raise TimeoutError("native_search_timeout")
        if reply.get("error"):
            raise RuntimeError("native_search_failed")
        results: Sequence[object] = reply["rows"]
        return results

    def _parse_candidate(
        self,
        item: Mapping[str, Any],
        attempt: _Attempt,
        rows: list[_Summary],
        deadline: float,
    ) -> None:
        if item.get("error") or item.get("_budget_exceeded"):
            attempt["status"] = "provider_unavailable"
            attempt["error_type"] = "NativeSearchError"
            return
        url = str(item.get("url") or item.get("href") or "")
        body = str(item.get("body") or item.get("snippet") or "")
        if not body.strip():
            attempt["rejections"].append({"url": url, "reason": "empty_summary"})
            return
        try:
            in_scope: Callable[[Mapping[str, str], str], bool] = trusted_snippet
            if not in_scope({"url": url}, "13_policy"):
                raise ValueError("source_outside_native_scope")
            proof = self._publication(url, deadline)
        except SEARCH_ERRORS as exc:
            reason = str(exc) if type(exc) is ValueError else type(exc).__name__
            attempt["rejections"].append({"url": url, "reason": reason})
            return
        rows.append(
            _Summary(
                title=str(item.get("title") or ""),
                body=body,
                url=url,
                date=proof["published_at"],
                published_at=proof["published_at"],
                publication_proof=proof,
                observed_at=datetime.now(UTC).isoformat(),
            )
        )

    def _publication(self, url: str, deadline: float) -> PublicationProof:
        if url not in self.verified:
            try:
                checked = self.bounded(
                    lambda: self._check_publication(url, deadline),
                    timeout=max(0, deadline - monotonic()),
                )
                if checked.get("_timeout"):
                    raise TimeoutError("publication_check_timeout")
                if checked.get("error") or checked.get("rejection"):
                    raise ValueError(checked.get("rejection") or checked["error"])
                self.verified[url] = checked["proof"]
            except SEARCH_ERRORS as exc:
                self.verified[url] = exc
        proof = self.verified[url]
        if isinstance(proof, Exception):
            raise proof
        return proof

    def _check_publication(self, url: str, deadline: float) -> dict[str, object]:
        try:
            proof = self.verify(
                self.http,
                url,
                cutoff=self.cutoff,
                lower=self.lower,
                deadline_at=deadline,
                cancellation=self.cancellation,
            )
        except ValueError as exc:
            return {"rejection": str(exc)}
        except SEARCH_ERRORS as exc:
            _LOGGER.warning("search.publication failed type=%s", type(exc).__name__)
            return {"rejection": type(exc).__name__}
        return {"proof": proof}

    def project(self, result: Mapping[str, Any]) -> dict[str, object]:
        data = result["data"]
        # Sentiment uses every accepted body. Only the first three clipped rows are displayed.
        data["snippets"] = {
            key: [
                {**row, "title": row["title"][:80], "body": row["body"][:200]}
                for row in rows[:3]
            ]
            for key, rows in self.accepted.items()
            if rows
        }
        data["policy_search_inputs"] = self.accepted
        data["policy_search_coverage"] = {
            row["topic"]: {
                "status": row["status"],
                "result_count": row["result_count"],
                "accepted_count": row["accepted_count"],
                "rejections": row["rejections"],
            }
            for row in self.trace
        }
        data["query_window"] = self._search_window()
        data["policy_evidence_basis"] = (
            "native DDGS summaries filtered by publisher publication/update dates; present-day search index"
        )
        sources: dict[str, dict[str, object]] = {
            key: {
                "provider": VERSION,
                "origin": "derived",
                "source_interface": "native_ddgs_search",
                "source_fields": ["policy_search_inputs." + key],
                "hypothesis": True,
                "historical_summary_version_proven": False,
            }
            for key in FIELDS
            if data.get(key) not in (None, "", "—")
        }
        if data["snippets"]:
            sources["snippets"] = {
                "provider": VERSION,
                "origin": "direct",
                "source_interface": "native_ddgs_search",
                "historical_search_index_replayed": False,
            }
        return {
            **result,
            "source": VERSION,
            "_source_trace": self.trace,
            "field_sources": sources,
        }
