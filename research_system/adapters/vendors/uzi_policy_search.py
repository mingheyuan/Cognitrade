"""Run all four native policy topics over publication-bounded search material."""
from datetime import date, datetime, time, timedelta, timezone
from importlib import import_module
import logging
import os
from pathlib import Path
from threading import Event
from time import monotonic
from types import SimpleNamespace

from research_system.adapters.vendors.tushare_native_rules import compile_native_functions, trusted_snippet
from research_system.adapters.vendors.unified_web_search import SEARCH_ERRORS
from research_system.adapters.vendors.uzi_request_timeout import remaining_request_budget

_LOGGER = logging.getLogger(__name__)

VERSION = "native-policy-topics-pit-v1"
FIELDS = ("policy_dir", "subsidy", "monitoring", "anti_trust")


def collect_policy_search(*, industry, as_of_date, cutoff_at=None, workspace_root,
                          deadline_at=None, cancellation=None, search=None, http=None):
    """Native main owns queries, sentiment and display limits; host owns dates.

    Today’s search index is not a replay of a historical index. Publisher dates
    bound admitted evidence; capture/version limitations remain in provenance.
    """
    import requests
    from domain_packs.finance_ashare.vendor.uzi_3_9_2.source_priority import _bounded_enrichment
    from research_system.market_data.contracts import cutoff_at_for_date
    from research_system.market_data.native_macro import verify_search_publication

    target = as_of_date or datetime.now().astimezone().date()
    cutoff = cutoff_at or cutoff_at_for_date(target, "Asia/Shanghai")
    lower = cutoff_at_for_date(target - timedelta(days=365), "Asia/Shanghai")
    remaining = remaining_request_budget()
    deadline = min(deadline_at or monotonic() + 120,
                   monotonic() + remaining - 0.5 if remaining is not None else float("inf"))
    cancellation = cancellation or Event()
    if search is None:
        from research_system.adapters.vendors.unified_web_search import (
            configured_compliant_providers,
            unified_search,
        )
        from research_system.adapters.vendors.uzi_web_search_adapter import TRUSTED_DOMAINS_BY_DIM

        if configured_compliant_providers():
            cache_dir = Path(workspace_root) / "cache" / "unified_search"

            def _compliant_policy_search(query_text, *, dim_key, max_results):
                # Strip inline after:/before: tokens since Tavily/Exa take explicit date params.
                import re as _re
                m_after = _re.search(r"after:(\d{4}-\d{2}-\d{2})", query_text)
                m_before = _re.search(r"before:(\d{4}-\d{2}-\d{2})", query_text)
                clean_q = _re.sub(r"\s*(?:after|before):\d{4}-\d{2}-\d{2}", "", query_text).strip()
                fetch_n = max(int(max_results) * 2, 8)
                reply = unified_search(
                    clean_q,
                    domains=TRUSTED_DOMAINS_BY_DIM.get("policy", ()),
                    start_date=m_after.group(1) if m_after else None,
                    end_date=m_before.group(1) if m_before else None,
                    max_results=fetch_n,
                    cache_dir=cache_dir,
                    allow_ddgs_fallback=False,
                )
                combined = list(reply["results"]) if reply["status"] == "ok" else []
                # If Exa is also configured alongside Tavily, append Exa candidates so
                # TLS-broken provincial .gov.cn URLs do not starve a policy topic.
                providers_names = [p[0] for p in configured_compliant_providers()]
                if "exa" in providers_names and reply.get("provider") != "exa":
                    exa_reply = unified_search(
                        clean_q,
                        domains=TRUSTED_DOMAINS_BY_DIM.get("policy", ()),
                        start_date=m_after.group(1) if m_after else None,
                        end_date=m_before.group(1) if m_before else None,
                        max_results=fetch_n,
                        cache_dir=cache_dir,
                        allow_ddgs_fallback=False,
                        prefer_provider="exa",
                    )
                    if exa_reply["status"] == "ok":
                        seen_urls = {str(r.get("url") or "") for r in combined}
                        for r in exa_reply["results"]:
                            u = str(r.get("url") or "")
                            if u and u not in seen_urls:
                                seen_urls.add(u)
                                combined.append(r)
                if not combined and reply["status"] in ("blocked", "rate_limited", "error"):
                    return [{"error": f"{reply['provider']}:{reply['status']}"}]
                return combined

            search = _compliant_policy_search
        else:
            from domain_packs.finance_ashare.vendor.uzi_3_9_2.runtime import Uzi392FetcherRuntime
            Uzi392FetcherRuntime(workspace_root=Path(workspace_root))
            search = import_module("lib.web_search").search_trusted
    trace, accepted, verified = [], {}, {}
    owned_http = http is None
    if owned_http:
        http = requests.Session()
        http.headers.update({
            "User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36",
            "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8",
        })

    def bounded_search(original_query, *, dim_key, max_results):
        topic = FIELDS[len(trace)]
        query = (f"{original_query} after:{(target - timedelta(days=365)).isoformat()} "
                 f"before:{(target + timedelta(days=1)).isoformat()}")
        attempt = {"source_id": "ddgs", "provider_id": VERSION, "topic": topic,
                   "original_query": original_query, "query": query,
                   "query_window": {"start": (target - timedelta(days=365)).isoformat(), "end": target.isoformat()},
                   "publication_cutoff": cutoff.isoformat(), "cache_basis": "complete_query_sha256",
                   "status": "no_data", "result_count": 0, "accepted_count": 0, "rejections": []}
        trace.append(attempt)
        rows = accepted[topic] = []
        # Reserve a fair portion for every topic rather than letting slow page
        # checks for the first topic consume the entire collection allowance.
        topic_deadline = min(deadline, monotonic() + max(0, deadline - monotonic()) / (5 - len(trace)))
        if cancellation.is_set() or topic_deadline <= monotonic():
            attempt["status"] = "cancelled" if cancellation.is_set() else "budget_exhausted"
            return rows
        try:
            timeout = min(max(float(os.environ.get("UZI_DDG_TIMEOUT", "10")), 1),
                          max(0, topic_deadline - monotonic() - 0.1))
            reply = _bounded_enrichment(lambda: {"rows": search(query, dim_key=dim_key, max_results=max_results)}, timeout=timeout)
            if reply.get("_timeout"):
                raise TimeoutError("native_search_timeout")
            if reply.get("error"):
                raise RuntimeError("native_search_failed")
            results = reply["rows"]
            attempt["result_count"] = len(results)
            for item in results:
                if len(rows) >= max_results:
                    break
                if cancellation.is_set() or monotonic() >= topic_deadline:
                    attempt["budget_exhausted"] = True
                    break
                if not isinstance(item, dict):
                    continue
                if item.get("error") or item.get("_budget_exceeded"):
                    attempt.update(status="provider_unavailable", error_type="NativeSearchError")
                    continue
                url = str(item.get("url") or item.get("href") or "")
                body = str(item.get("body") or item.get("snippet") or "")
                if not body.strip():
                    attempt["rejections"].append({"url": url, "reason": "empty_summary"})
                    continue
                try:
                    if not trusted_snippet({"url": url}, "13_policy"):
                        raise ValueError("source_outside_native_scope")
                    if url not in verified:
                        try:
                            def check_publication(url=url):
                                try:
                                    return {"proof": verify_search_publication(http, url, cutoff=cutoff,
                                        lower=lower, deadline_at=topic_deadline, cancellation=cancellation)}
                                except ValueError as exc:
                                    return {"rejection": str(exc)}
                                except SEARCH_ERRORS as exc:
                                    _LOGGER.warning("search.publication failed type=%s", type(exc).__name__)
                                    return {"rejection": type(exc).__name__}
                            checked = _bounded_enrichment(check_publication, timeout=max(0, topic_deadline - monotonic()))
                            if checked.get("_timeout"):
                                raise TimeoutError("publication_check_timeout")
                            if checked.get("error") or checked.get("rejection"):
                                raise ValueError(checked.get("rejection") or checked["error"])
                            verified[url] = checked["proof"]
                        except SEARCH_ERRORS as exc:
                            verified[url] = exc
                    proof = verified[url]
                    if isinstance(proof, Exception):
                        raise proof
                except SEARCH_ERRORS as exc:
                    attempt["rejections"].append({"url": url, "reason": str(exc) if type(exc) is ValueError else type(exc).__name__})
                    continue
                rows.append({"title": str(item.get("title") or ""), "body": body, "url": url,
                             "date": proof["published_at"], "published_at": proof["published_at"],
                             "publication_proof": proof, "observed_at": datetime.now(timezone.utc).isoformat()})
            attempt["accepted_count"] = len(rows)
            if rows:
                attempt["status"] = "available"
            elif attempt.get("budget_exhausted"):
                attempt["status"] = "budget_exhausted"
        except SEARCH_ERRORS as exc:
            _LOGGER.warning("search.policy failed type=%s", type(exc).__name__)
            attempt.update(status="provider_unavailable", error_type=type(exc).__name__)
        return rows

    # Run the exact pinned main over the admitted summaries. In particular,
    # all four full summaries feed the rule; only display snippets truncate.
    namespace = {"datetime": SimpleNamespace(now=lambda: datetime.combine(target, time.min)),
                 "search_trusted": bounded_search, "_fetch_cfachina_titles": lambda **_: []}
    try:
        exec(compile_native_functions("fetch_policy.py", ("main",)), namespace)
        result = namespace["main"](industry)
    finally:
        if owned_http:
            http.close()
    data = result["data"]
    # Pinned display projection removes dates. Preserve those alongside each
    # displayed summary so historical ingestion can independently enforce PIT.
    data["snippets"] = {key: [{**row, "title": row["title"][:80], "body": row["body"][:200]}
                              for row in rows[:3]] for key, rows in accepted.items() if rows}
    data["policy_search_inputs"] = accepted
    data["policy_search_coverage"] = {row["topic"]: {key: row[key] for key in
        ("status", "result_count", "accepted_count", "rejections")} for row in trace}
    data["query_window"] = {"start": (target - timedelta(days=365)).isoformat(), "end": target.isoformat()}
    data["policy_evidence_basis"] = "native DDGS summaries filtered by publisher publication/update dates; present-day search index"
    sources = {key: {"provider": VERSION, "origin": "derived", "source_interface": "native_ddgs_search",
                    "source_fields": ["policy_search_inputs." + key], "hypothesis": True,
                    "historical_summary_version_proven": False}
               for key in FIELDS if data.get(key) not in (None, "", "—")}
    if data["snippets"]:
        sources["snippets"] = {"provider": VERSION, "origin": "direct", "source_interface": "native_ddgs_search",
                               "historical_search_index_replayed": False}
    return {**result, "source": VERSION, "_source_trace": trace, "field_sources": sources}
