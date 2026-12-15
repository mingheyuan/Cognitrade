"""Disambiguate native search caches and route compliant search APIs without modifying pinned UZI scripts."""
import importlib
import json
import logging
import re
import sys
from functools import wraps
from hashlib import sha256
from threading import Lock

_LOGGER = logging.getLogger(__name__)
_LOCK = Lock()
_SITE_GROUP_RE = re.compile(r"^\(\s*((?:site:[^\s\)]+(?:\s+OR\s+)?)+)\s*\)\s*", re.IGNORECASE)
_SITE_TOKEN_RE = re.compile(r"site:([^\s\)]+)", re.IGNORECASE)
_AFTER_RE = re.compile(r"\bafter:(\d{4}-\d{2}-\d{2})\b")
_BEFORE_RE = re.compile(r"\bbefore:(\d{4}-\d{2}-\d{2})\b")


def _parse_native_query(query: str) -> tuple[str, tuple[str, ...], str | None, str | None]:
    text = str(query or "").strip()
    domains: list[str] = []
    m_group = _SITE_GROUP_RE.match(text)
    if m_group:
        domains = _SITE_TOKEN_RE.findall(m_group.group(1))
        text = text[m_group.end():].strip()
    else:
        single_sites = _SITE_TOKEN_RE.findall(text)
        if single_sites:
            domains = single_sites
            text = _SITE_TOKEN_RE.sub("", text).strip()
    m_after = _AFTER_RE.search(text)
    m_before = _BEFORE_RE.search(text)
    start_date = m_after.group(1) if m_after else None
    end_date = m_before.group(1) if m_before else None
    text = _AFTER_RE.sub("", text)
    text = _BEFORE_RE.sub("", text)
    text = re.sub(r"\s+", " ", text).strip()
    return text, tuple(domains), start_date, end_date


def install_native_search_cache_identity() -> None:
    # search_trusted resolves search through its module globals, including when
    # the fetcher imported search_trusted before this boundary was initialized.
    with _LOCK:
        module = importlib.import_module("lib.web_search")
        original = module.search
        if getattr(original, "_complete_query_cache", False):
            # Still rebind any fetcher module that did `from lib.web_search import search`
            # before this hook was installed (e.g. fetch_trap_signals in spawned workers).
            _rebind_imported_search(original)
            return

        @wraps(original)
        def search(query, max_results=10, cache_key_prefix="ws"):
            from research_system.adapters.vendors.unified_web_search import (
                configured_compliant_providers,
                unified_search,
            )

            # Respect explicit test monkeypatches of module._ddg_search.
            ddg_is_native = getattr(module._ddg_search, "__module__", "") == "lib.web_search"
            if ddg_is_native and configured_compliant_providers():
                clean_q, domains, start_date, end_date = _parse_native_query(query)
                if clean_q:
                    reply = unified_search(
                        clean_q,
                        domains=domains,
                        start_date=start_date,
                        end_date=end_date,
                        max_results=max_results,
                        allow_ddgs_fallback=False,
                    )
                    if reply["status"] == "ok":
                        return reply["results"]
                    if reply["status"] in ("blocked", "rate_limited", "error"):
                        return [{"error": f"{reply['provider']}:{reply['status']}"}]
                    return []

            identity = json.dumps([query, max_results, cache_key_prefix], ensure_ascii=False)
            prefix = "query_v2_" + sha256(identity.encode("utf-8")).hexdigest()
            return original(query, max_results=max_results, cache_key_prefix=prefix)

        search._complete_query_cache = True
        search._wrapped_original = original
        module.search = search
        _rebind_imported_search(search, original=original)


def _rebind_imported_search(wrapped_search, *, original=None) -> None:
    target_orig = original or getattr(wrapped_search, "_wrapped_original", None)
    if target_orig is None:
        return
    for mod_name, mod in list(sys.modules.items()):
        if not mod_name or mod_name == "lib.web_search" or mod is None:
            continue
        for attr in ("search", "web_search"):
            if getattr(mod, attr, None) is target_orig:
                try:
                    setattr(mod, attr, wrapped_search)
                except (AttributeError, TypeError) as exc:
                    # Read-only module proxies cannot rebind names imported before the hook.
                    _LOGGER.warning("search.cache rebind failed attr=%s type=%s", attr, type(exc).__name__)
