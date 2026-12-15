"""Unified host web-search layer with SHA-256 caching, no-error caching,
explicit anti-bot/rate-limit reporting, and compliant API backends (Tavily / Exa / Serper).

Eliminates the three systemic flaws of pinned vendor lib/web_search.py:
1. Full-query SHA-256 cache keys (fixes 100-char site: prefix collision across dimensions/stocks).
2. Strict no-error caching (never persists timeouts, HTTP 202 CAPTCHAs, or rate limits).
3. Explicit status enum ("ok" | "empty" | "blocked" | "rate_limited" | "error")
   so callers never mistake anti-bot blocks for verified absence of evidence.
"""
from __future__ import annotations

import hashlib
import json
import logging
import os
import threading
import time
from datetime import date
from itertools import count
from pathlib import Path
from typing import Any

import requests

from research_system.adapters.vendors.provider_execution import SourceFailure

_LOGGER = logging.getLogger(__name__)
_FAILURES = count(1)
SEARCH_ERRORS = (OSError, ValueError, TypeError, LookupError, OverflowError, RuntimeError, AttributeError, ImportError)
POLICY = "unified-web-search-v1"
_MEM_CACHE_LOCK = threading.Lock()
_MEM_CACHE: dict[str, tuple[float, list[dict[str, Any]]]] = {}
_GARBAGE = ("拼音", "汉语", "通用规范汉字", "部首", "笔画", "Unicode", "字形演变")

_BLOCK_SIGNALS = (
    "anomalydetectionblock",
    "captcha",
    "ratelimit",
    "202",
    "429",
    "too many requests",
    "verify you are human",
)


def _cache_key(
    *,
    provider: str,
    query: str,
    domains: tuple[str, ...],
    start_date: str | None,
    end_date: str | None,
    max_results: int,
) -> str:
    payload = json.dumps(
        {
            "v": POLICY,
            "provider": provider,
            "query": query.strip(),
            "domains": list(domains),
            "start_date": start_date,
            "end_date": end_date,
            "max_results": max_results,
        },
        sort_keys=True,
        ensure_ascii=False,
    )
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def _disk_cache_path(key: str, cache_dir: Path | None) -> Path | None:
    if cache_dir is None:
        return None
    cache_dir.mkdir(parents=True, exist_ok=True)
    return cache_dir / f"{key}.json"


def _read_cache(key: str, *, ttl_seconds: int, cache_dir: Path | None) -> list[dict[str, Any]] | None:
    now = time.time()
    with _MEM_CACHE_LOCK:
        hit = _MEM_CACHE.get(key)
        if hit and (now - hit[0]) < ttl_seconds:
            return list(hit[1])
    path = _disk_cache_path(key, cache_dir)
    if path and path.exists():
        try:
            doc = json.loads(path.read_text(encoding="utf-8"))
            if isinstance(doc, dict) and doc.get("status") == "ok" and (now - float(doc.get("ts", 0))) < ttl_seconds:
                rows = doc.get("results")
                if isinstance(rows, list) and rows:
                    with _MEM_CACHE_LOCK:
                        _MEM_CACHE[key] = (float(doc["ts"]), list(rows))
                    return list(rows)
        except (OSError, ValueError, TypeError) as exc:
            # A damaged entry cannot prove a previous successful retrieval.
            _LOGGER.warning("search.cache read failed type=%s", type(exc).__name__)
    return None


def _write_cache(key: str, results: list[dict[str, Any]], *, cache_dir: Path | None) -> None:
    # Strictly NEVER cache empty or error results.
    if not results or any(r.get("error") for r in results):
        return
    now = time.time()
    with _MEM_CACHE_LOCK:
        _MEM_CACHE[key] = (now, list(results))
    path = _disk_cache_path(key, cache_dir)
    if path:
        try:
            path.write_text(
                json.dumps({"ts": now, "status": "ok", "results": results}, ensure_ascii=False),
                encoding="utf-8",
            )
        except OSError as exc:
            # The in-memory result is already usable if disk persistence fails.
            _LOGGER.warning("search.cache write failed type=%s", type(exc).__name__)


def _is_garbage(row: dict[str, Any]) -> bool:
    text = f"{row.get('title', '')} {row.get('body', '')}"
    return sum(token in text for token in _GARBAGE) >= 2


def _classify_error(exc: Exception, status_code: int | None = None) -> str:
    msg = str(exc).lower()
    if status_code == 429 or "ratelimit" in msg or "429" in msg or "too many requests" in msg:
        return "rate_limited"
    if status_code in (202, 403) or any(sig in msg for sig in _BLOCK_SIGNALS):
        return "blocked"
    return "error"


def _search_tavily(
    query: str,
    *,
    api_key: str,
    domains: tuple[str, ...],
    start_date: str | None,
    end_date: str | None,
    max_results: int,
    timeout: float,
) -> list[dict[str, Any]]:
    payload: dict[str, Any] = {
        "api_key": api_key,
        "query": query,
        "search_depth": "basic",
        "max_results": max_results,
        "include_answer": False,
    }
    if domains:
        payload["include_domains"] = list(domains)
    if start_date:
        payload["start_date"] = start_date
    if end_date:
        payload["end_date"] = end_date
    resp = requests.post("https://api.tavily.com/search", json=payload, timeout=timeout)
    if resp.status_code == 429:
        raise RuntimeError("tavily rate limit 429")
    resp.raise_for_status()
    rows = []
    for item in (resp.json() or {}).get("results") or []:
        rows.append({
            "title": str(item.get("title") or "").strip(),
            "body": str(item.get("content") or "").strip(),
            "url": str(item.get("url") or "").strip(),
            "published_at": item.get("published_date"),
            "source": "tavily",
        })
    return rows


def _search_exa(
    query: str,
    *,
    api_key: str,
    domains: tuple[str, ...],
    start_date: str | None,
    end_date: str | None,
    max_results: int,
    timeout: float,
) -> list[dict[str, Any]]:
    payload: dict[str, Any] = {
        "query": query,
        "numResults": max_results,
        "type": "auto",
        "contents": {"text": {"maxCharacters": 800}},
    }
    if domains:
        payload["includeDomains"] = list(domains)
    if start_date:
        payload["startPublishedDate"] = f"{start_date}T00:00:00.000Z"
    if end_date:
        payload["endPublishedDate"] = f"{end_date}T23:59:59.999Z"
    resp = requests.post(
        "https://api.exa.ai/search",
        json=payload,
        headers={"x-api-key": api_key, "Content-Type": "application/json"},
        timeout=timeout,
    )
    if resp.status_code == 429:
        raise RuntimeError("exa rate limit 429")
    resp.raise_for_status()
    rows = []
    for item in (resp.json() or {}).get("results") or []:
        rows.append({
            "title": str(item.get("title") or "").strip(),
            "body": str(item.get("text") or " ".join(item.get("highlights") or [])).strip(),
            "url": str(item.get("url") or "").strip(),
            "published_at": item.get("publishedDate"),
            "source": "exa",
        })
    return rows


def _search_serper(
    query: str,
    *,
    api_key: str,
    domains: tuple[str, ...],
    start_date: str | None,
    end_date: str | None,
    max_results: int,
    timeout: float,
) -> list[dict[str, Any]]:
    scoped = query
    if domains:
        scoped = f"({' OR '.join(f'site:{d}' for d in domains[:10])}) {scoped}"
    if start_date:
        scoped = f"{scoped} after:{start_date}"
    if end_date:
        scoped = f"{scoped} before:{end_date}"
    resp = requests.post(
        "https://google.serper.dev/search",
        json={"q": scoped, "num": max_results, "gl": "cn", "hl": "zh-cn"},
        headers={"X-API-KEY": api_key, "Content-Type": "application/json"},
        timeout=timeout,
    )
    if resp.status_code == 429:
        raise RuntimeError("serper rate limit 429")
    resp.raise_for_status()
    rows = []
    for item in (resp.json() or {}).get("organic") or []:
        rows.append({
            "title": str(item.get("title") or "").strip(),
            "body": str(item.get("snippet") or "").strip(),
            "url": str(item.get("link") or "").strip(),
            "published_at": item.get("date"),
            "source": "serper",
        })
    return rows


def configured_compliant_providers() -> list[tuple[str, str]]:
    """Return configured compliant search API providers in priority order."""
    candidates = [
        ("tavily", os.environ.get("TAVILY_API_KEY", "").strip()),
        ("exa", os.environ.get("EXA_API_KEY", "").strip()),
        ("serper", os.environ.get("SERPER_API_KEY", "").strip()),
    ]
    return [(name, key) for name, key in candidates if key]


def unified_search(
    query: str,
    *,
    domains: tuple[str, ...] = (),
    start_date: date | str | None = None,
    end_date: date | str | None = None,
    max_results: int = 8,
    timeout: float = 12.0,
    ttl_seconds: int | None = None,
    cache_dir: Path | None = None,
    allow_ddgs_fallback: bool = True,
    prefer_provider: str | None = None,
) -> dict[str, Any]:
    """Execute a cached, SHA-256-keyed, anti-bot-aware search across compliant APIs."""
    start_str = start_date.isoformat() if isinstance(start_date, date) else (str(start_date)[:10] if start_date else None)
    end_str = end_date.isoformat() if isinstance(end_date, date) else (str(end_date)[:10] if end_date else None)
    ttl = ttl_seconds if ttl_seconds is not None else (7 * 86400 if end_str else 24 * 3600)

    providers = configured_compliant_providers()
    if prefer_provider:
        providers = sorted(providers, key=lambda item: 0 if item[0] == prefer_provider else 1)
    attempts: list[dict[str, Any]] = []

    for provider_name, api_key in providers:
        key = _cache_key(
            provider=provider_name, query=query, domains=domains,
            start_date=start_str, end_date=end_str, max_results=max_results,
        )
        cached_rows = _read_cache(key, ttl_seconds=ttl, cache_dir=cache_dir)
        if cached_rows is not None:
            return {
                "status": "ok",
                "provider": provider_name,
                "from_cache": True,
                "cache_key": key,
                "results": cached_rows,
                "attempts": [{"provider": provider_name, "status": "ok", "from_cache": True, "count": len(cached_rows)}],
            }
        try:
            if provider_name == "tavily":
                raw = _search_tavily(query, api_key=api_key, domains=domains, start_date=start_str, end_date=end_str, max_results=max_results, timeout=timeout)
            elif provider_name == "exa":
                raw = _search_exa(query, api_key=api_key, domains=domains, start_date=start_str, end_date=end_str, max_results=max_results, timeout=timeout)
            else:
                raw = _search_serper(query, api_key=api_key, domains=domains, start_date=start_str, end_date=end_str, max_results=max_results, timeout=timeout)
            rows = [r for r in raw if not _is_garbage(r) and (r.get("title") or r.get("body"))]
            if rows:
                _write_cache(key, rows, cache_dir=cache_dir)
                attempts.append({"provider": provider_name, "status": "ok", "from_cache": False, "count": len(rows)})
                return {
                    "status": "ok",
                    "provider": provider_name,
                    "from_cache": False,
                    "cache_key": key,
                    "results": rows,
                    "attempts": attempts,
                }
            attempts.append({"provider": provider_name, "status": "empty", "from_cache": False, "count": 0})
        except SEARCH_ERRORS as exc:
            failure = SourceFailure.from_exception(exc, type(exc).__name__)
            _LOGGER.warning("search.api failed reason=%s type=%s", failure.reason_code, failure.error_type)
            response = exc.response if isinstance(exc, requests.RequestException) else None
            status_code = response.status_code if response is not None else None
            err_status = _classify_error(exc, status_code=status_code)
            attempts.append({"provider": provider_name, "status": err_status, "error_type": type(exc).__name__})

    if allow_ddgs_fallback:
        key = _cache_key(
            provider="ddgs", query=query, domains=domains,
            start_date=start_str, end_date=end_str, max_results=max_results,
        )
        cached_rows = _read_cache(key, ttl_seconds=ttl, cache_dir=cache_dir)
        if cached_rows is not None:
            return {
                "status": "ok",
                "provider": "ddgs",
                "from_cache": True,
                "cache_key": key,
                "results": cached_rows,
                "attempts": attempts + [{"provider": "ddgs", "status": "ok", "from_cache": True, "count": len(cached_rows)}],
            }
        try:
            from ddgs import DDGS
            scoped = query
            if domains:
                scoped = f"({' OR '.join(f'site:{d}' for d in domains[:6])}) {scoped}"
            if start_str:
                scoped = f"{scoped} after:{start_str}"
            if end_str:
                scoped = f"{scoped} before:{end_str}"
            with DDGS(timeout=timeout) as client:
                raw = list(client.text(scoped, region="cn-zh", safesearch="off", max_results=max_results))
            rows = [
                {
                    "title": str(r.get("title") or "").strip(),
                    "body": str(r.get("body") or r.get("snippet") or "").strip(),
                    "url": str(r.get("href") or r.get("url") or "").strip(),
                    "source": "ddgs",
                }
                for r in raw
            ]
            rows = [r for r in rows if not _is_garbage(r) and (r.get("title") or r.get("body"))]
            if rows:
                _write_cache(key, rows, cache_dir=cache_dir)
                attempts.append({"provider": "ddgs", "status": "ok", "from_cache": False, "count": len(rows)})
                return {
                    "status": "ok",
                    "provider": "ddgs",
                    "from_cache": False,
                    "cache_key": key,
                    "results": rows,
                    "attempts": attempts,
                }
            attempts.append({"provider": "ddgs", "status": "empty", "from_cache": False, "count": 0})
        except Exception as exc:  # noqa: BLE001 - DDGS engines expose independent SDK and transport exceptions
            _LOGGER.error("search.ddgs failed type=%s count=%d", type(exc).__name__, next(_FAILURES))
            err_status = _classify_error(exc)
            attempts.append({"provider": "ddgs", "status": err_status, "error_type": type(exc).__name__})

    final_status = (
        "blocked" if any(a["status"] == "blocked" for a in attempts)
        else "rate_limited" if any(a["status"] == "rate_limited" for a in attempts)
        else "error" if any(a["status"] == "error" for a in attempts)
        else "empty"
    )
    return {
        "status": final_status,
        "provider": attempts[-1]["provider"] if attempts else "none",
        "from_cache": False,
        "cache_key": None,
        "results": [],
        "attempts": attempts,
    }
