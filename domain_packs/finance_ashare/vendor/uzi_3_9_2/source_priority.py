"""Host source policy at native leaf boundaries; pinned scripts stay unchanged."""
from __future__ import annotations

import builtins
import hashlib
import importlib
import json
import logging
import math
import queue
import threading
import time
from contextlib import contextmanager
from contextvars import ContextVar, copy_context
from datetime import date, datetime
from copy import deepcopy
from functools import wraps
from types import FunctionType, ModuleType
from typing import Any, Callable
from zoneinfo import ZoneInfo


_SOURCE_DEADLINE = ContextVar("uzi_source_deadline", default=None)
_NATIVE_PRIORITY = ContextVar("uzi_native_source_priority", default=None)
_INSTALL_LOCK = threading.Lock()
_WAVE_TIMING_LOGGER = logging.getLogger(__name__)


class SourceDeadline:
    """Resolve a job budget when spawn serializes it, after scheduler queuing.

    The child receives a plain monotonic deadline, so imports and source setup
    consume the same per-job budget enforced by the parent's native scheduler.
    """
    def __init__(self, timeout, overall_deadline):
        self.timeout = timeout
        self.overall_deadline = overall_deadline

    def __float__(self):
        return min(time.monotonic() + self.timeout, self.overall_deadline)

    def __reduce__(self):
        return float, (float(self),)


@contextmanager
def source_deadline_scope(deadline):
    """Transport the existing scheduler's deadline into its worker process."""
    token = _SOURCE_DEADLINE.set(deadline)
    try:
        yield
    finally:
        _SOURCE_DEADLINE.reset(token)


def _native_settings():
    state = _NATIVE_PRIORITY.get()
    if state is not None:
        return state["settings"]
    from research_system.runtime.platform.settings import Settings
    return Settings.from_env()


def install_native_industry_priority():
    """Wrap the native main with request-local globals; pinned files stay intact.

    Dynamic imports in direct, legacy and pipeline lanes all reach this main.
    Only cninfo_metrics changes; other native fields use their original code.
    """
    with _INSTALL_LOCK:
        try:
            module = importlib.import_module("fetch_industry")
        except ModuleNotFoundError:
            return
        if getattr(module, "_cognitrade_company_csrc_installed", False):
            return
        original = module.main
        if not isinstance(original, FunctionType):
            return

        @wraps(original)
        def main(industry):
            state = _NATIVE_PRIORITY.get()
            if state is None or state["as_of_date"] is not None:
                return original(industry)
            namespace = dict(original.__globals__)
            legacy_metrics = namespace["_cninfo_industry_metrics"]

            def company_metrics(name):
                from research_system.adapters.vendors.akshare_pit_context_adapter import AkSharePitContextAdapter
                from research_system.adapters.vendors.uzi_request_timeout import uzi_request_timeout_scope, remaining_request_budget
                target = datetime.now(ZoneInfo("Asia/Shanghai")).date()
                deadline = _SOURCE_DEADLINE.get()
                remaining = remaining_request_budget()
                timeout = min(8.0, deadline-time.monotonic() if deadline is not None else 8.0,
                              remaining if remaining is not None else 8.0)
                trace, metrics, source = [], {}, {}
                try:
                    if timeout <= 0:
                        raise TimeoutError("industry classification deadline exceeded")
                    ticker = str(state["ticker"])
                    from lib.market_router import parse_ticker
                    if parse_ticker(ticker).market != "A":
                        raise ValueError("CSRC membership requires an A-share issuer")
                    with uzi_request_timeout_scope(timeout_seconds=min(4.0, timeout), total_timeout_seconds=timeout):
                        result = AkSharePitContextAdapter().get_company_cninfo_metrics(symbol=ticker, as_of_date=target)
                    metrics = result.get("metrics") or {}
                    source = result.get("field_source") or {}
                    trace = result.get("source_trace") or []
                except Exception as exc:
                    trace.append({"source_id": "cninfo.company_csrc_classification", "status": "provider_unavailable",
                                  "error_type": type(exc).__name__})
                if not metrics:
                    try:
                        metrics = legacy_metrics(name) or {}
                    except Exception as exc:
                        trace.append({"source_id": "cninfo.native_sw_csrc_mapping", "status": "provider_unavailable",
                                      "error_type": type(exc).__name__})
                    trace.append({"source_id": "cninfo.native_sw_csrc_mapping",
                                  "status": "available" if metrics else "no_data", "input_industry": name})
                    source = {"provider": "native_uzi_csrc_name_mapping", "origin": "direct", "hypothesis": False,
                              "source_interface": "p_sysapi1087", "classification_method": "native_sw_to_csrc_mapping",
                              "industry_name": metrics.get("industry_name_match"), "data_date": metrics.get("data_date")}
                # Atomic assignment avoids late enrichment mutating a returned
                # result; the caller copies this observation after its wait.
                state["industry_cninfo_observation"] = {"metrics": metrics, "source": source, "trace": trace}
                return metrics

            namespace["_cninfo_industry_metrics"] = company_metrics
            bound = FunctionType(original.__code__, namespace, original.__name__, original.__defaults__, original.__closure__)
            bound.__kwdefaults__ = original.__kwdefaults__
            return bound(industry)

        module.main = main
        module._cognitrade_company_csrc_installed = True


def install_native_provider_priority():
    """Install host dispatchers; the pinned provider methods remain unchanged.

    Instances retain no global token/client. Each chain gets separate endpoint
    clients, and the current request owns retry results and safe audit entries.
    """
    with _INSTALL_LOCK:
        providers = importlib.import_module("lib.providers")
        if getattr(providers, "_cognitrade_priority_installed", False):
            return
        native_class = importlib.import_module("lib.providers.tushare_provider")._TushareProvider
        original_chain = providers.get_provider_chain

        class EndpointProvider(native_class):
            def __init__(self, name):
                self.name = name
                self._pro = None

            def is_available(self):
                settings = _native_settings()
                return bool(settings.tushare_proxy_token and settings.tushare_proxy_url) if self.name == "tushare_proxy" else bool(settings.tushare_token)

            def _get_pro(self):
                if self._pro is None:
                    from research_system.adapters.vendors.tushare_client import create_tushare_client
                    settings = _native_settings()
                    proxy = self.name == "tushare_proxy"
                    self._pro = create_tushare_client(
                        settings.tushare_proxy_token if proxy else settings.tushare_token,
                        endpoint=settings.tushare_proxy_url if proxy else None,
                        timeout=settings.tushare_request_timeout_seconds, source_id=self.name,
                    )
                return self._pro

            def _ts_code(self, code):
                from research_system.adapters.vendors.tushare_utils import tushare_code
                return tushare_code(code)

            def fetch_kline_a(self, code, period="daily", start="20200101", adjust="qfq"):
                # The pinned optional provider predates priority routing. Do
                # not promote its daily-only/implicit-unadjusted behavior to a
                # successful weekly or adjusted response at this boundary.
                if period != "daily":
                    raise providers.ProviderError("unsupported kline period")
                if adjust not in {"", None, "qfq", "hfq"}:
                    raise providers.ProviderError("unsupported kline adjustment")
                pro = self._get_pro()
                ts_code = self._ts_code(code)
                frame = pro.daily(ts_code=ts_code, start_date=start)
                if frame is None or frame.empty:
                    raise providers.ProviderError("empty daily response")
                frame = frame.copy().sort_values("trade_date")
                if adjust in {"qfq", "hfq"}:
                    factors = pro.adj_factor(ts_code=ts_code, start_date=start)
                    if factors is None or factors.empty:
                        raise providers.ProviderError("adjustment factors unavailable")
                    frame = frame.merge(factors[["trade_date", "adj_factor"]], on="trade_date", how="left", validate="many_to_one")
                    ratios = frame["adj_factor"].map(float)
                    if not ratios.map(lambda value: math.isfinite(value) and value > 0).all():
                        raise providers.ProviderError("adjustment factors incomplete")
                    anchor = ratios.iloc[-1 if adjust == "qfq" else 0]
                    ratios = ratios / anchor
                    for column in ("open", "high", "low", "close", "pre_close"):
                        if column in frame:
                            frame[column] = frame[column] * ratios
                from research_system.adapters.vendors.tushare_market_adapter import TuShareMarketAdapter
                rows = []
                for record in frame.to_dict("records"):
                    day = str(record["trade_date"])
                    rows.append({
                        "日期": f"{day[:4]}-{day[4:6]}-{day[6:8]}",
                        "开盘": float(record.get("open", 0) or 0),
                        "收盘": float(record.get("close", 0) or 0),
                        "最高": float(record.get("high", 0) or 0),
                        "最低": float(record.get("low", 0) or 0),
                        "成交量": float(record.get("vol", 0) or 0),
                        "成交额": TuShareMarketAdapter._amount_yuan(record.get("amount")),
                        "涨跌幅": float(record.get("pct_chg", 0) or 0),
                    })
                return rows

            def __getattribute__(self, name):
                method = super().__getattribute__(name)
                if not name.startswith("fetch_") or not callable(method):
                    return method

                def invoke(*args, **kwargs):
                    state = _NATIVE_PRIORITY.get()
                    key = (self.name, name, repr(args), repr(sorted(kwargs.items())))
                    if state is not None:
                        code = str(kwargs.get("code", args[0] if args else "")).split(".")[0]
                        if name == "fetch_kline_a" and code == state["ticker"].split(".")[0] and self.name in state["kline_attempted"]:
                            raise providers.ProviderError(f"{self.name}: already attempted by dimension source chain")
                        cached = state["methods"].get(key)
                        if cached is not None:
                            ok, data = cached
                            if ok:
                                return deepcopy(data)
                            raise providers.ProviderError(data)
                    try:
                        data = method(*args, **kwargs)
                        # The native financial method sets ok even when all
                        # three statements are empty; this must fall through.
                        empty = not data or name == "fetch_financials_a" and not any(data.get(field) for field in ("income", "balance", "cashflow"))
                        if empty:
                            raise providers.ProviderError("empty response")
                    except Exception as exc:
                        error = f"{self.name}.{name}: {type(exc).__name__}"
                        if state is not None:
                            state["methods"][key] = (False, error)
                            state["trace"].append({"source_id": self.name, "provider_id": self.name, "method": name, "status": "provider_unavailable", "error_type": type(exc).__name__})
                        raise providers.ProviderError(error) from None
                    if state is not None:
                        state["methods"][key] = (True, deepcopy(data))
                        state["trace"].append({"source_id": self.name, "provider_id": self.name, "method": name, "status": "available"})
                    return data
                return invoke

        def ordered_chain(dim, market="A"):
            # Keep configured lower-priority membership and relative ordering.
            tail = original_chain(dim, market)
            prefix = [EndpointProvider(name) for name in ("tushare_proxy", "tushare")]
            prefix = [p for p in prefix if market in p.markets and p.is_available()]
            return prefix + [p for p in tail if p.name not in {"tushare_proxy", "tushare"}]

        providers.register(EndpointProvider("tushare_proxy"))
        providers.register(EndpointProvider("tushare"))
        providers.get_provider_chain = ordered_chain
        sources = importlib.import_module("lib.data_sources")
        original_kline = sources._kline_a_share_chain

        def kline_priority(ti, period, start, adjust):
            # Only prepend the two new priority tiers; leave all six existing
            # native fallbacks and their internal retry behavior in place.
            for provider in ordered_chain("kline", "A"):
                if provider.name not in {"tushare_proxy", "tushare"}:
                    continue
                try:
                    rows = provider.fetch_kline_a(code=ti.code, period=period, start=start, adjust=adjust)
                    if rows:
                        return rows
                except providers.ProviderError:
                    pass
            return original_kline(ti, period, start, adjust)

        sources._kline_a_share_chain = kline_priority
        # The native global-peer fetcher constructs this provider internally.
        # Bind the current request's endpoints and deadline at construction,
        # while leaving every pinned source file unchanged.
        global_peers = importlib.import_module("lib.global_peers")
        from research_system.adapters.vendors.uzi_global_peer_adapter import (
            YahooFxProvider as HostFxProvider, YahooGlobalPeerProvider as HostGlobalProvider, apply_yearly_fx,
        )

        class RequestFxProvider(HostFxProvider):
            def __init__(self, session=None, timeout=12.0):
                state = _NATIVE_PRIORITY.get() or {}
                super().__init__(session=session, timeout=timeout,
                    settings=_native_settings(), as_of_date=state.get("as_of_date"),
                    trace=state.get("trace"), deadline=_SOURCE_DEADLINE.get())

        global_peers.YahooFxProvider = RequestFxProvider

        class RequestGlobalProvider(HostGlobalProvider):
            def __init__(self, session=None, yf_module=None, timeout=12.0):
                state = _NATIVE_PRIORITY.get() or {}
                super().__init__(session=session, yf_module=yf_module, timeout=timeout,
                    settings=_native_settings(), as_of_date=state.get("as_of_date"),
                    trace=state.get("trace"), deadline=_SOURCE_DEADLINE.get())

        global_peers.YahooGlobalPeerProvider = RequestGlobalProvider
        global_peers.apply_yearly_fx = apply_yearly_fx
        providers._cognitrade_priority_installed = True


def source_policy_cache_key() -> str | None:
    """Version source preference without persisting or hashing credentials."""
    from research_system.adapters.vendors.tushare_client import (
        DEFAULT_TUSHARE_PROXY_URL, validate_tushare_endpoint,
    )
    from research_system.runtime.platform.settings import Settings

    # Match the gateway's factory, including .env-backed direct runtime calls.
    settings = Settings.from_env()
    proxy_url = str(settings.tushare_proxy_url or DEFAULT_TUSHARE_PROXY_URL).strip()
    proxy_enabled = bool(settings.tushare_proxy_token and proxy_url)
    official_enabled = bool(settings.tushare_token)
    if not proxy_enabled and not official_enabled:
        return None
    if proxy_enabled:
        try:
            proxy_url = validate_tushare_endpoint(proxy_url)
        except ValueError:
            # Invalid endpoint configuration must not encode URL credentials in
            # cache identities; the actual router will record its safe error.
            proxy_url = "invalid-endpoint"
    policy = {"version": 23, "proxy": proxy_enabled, "official": official_enabled,
              "proxy_url": proxy_url if proxy_enabled else ""}
    digest = hashlib.sha256(json.dumps(policy, sort_keys=True).encode()).hexdigest()[:12]
    return f"source-priority-v23-{digest}"


_MINI_RACER_FALLBACK_DIMS = frozenset({"7_industry", "10_valuation", "12_capital_flow"})


@contextmanager
def _mini_racer_fallback_lock(dimension: str, *, deadline: float | None):
    """Cross-process POSIX flock protecting native mini_racer fallback.

    Only acquired when a mini_racer-capable dimension actually enters native
    fallback inside a spawned worker (_SOURCE_DEADLINE is set). If the worker
    crashes or is SIGKILLed while holding flock, the OS kernel releases it
    immediately upon process exit.
    """
    if dimension not in _MINI_RACER_FALLBACK_DIMS or deadline is None:
        yield True
        return
    try:
        import fcntl
        from pathlib import Path
        cache_mod = importlib.import_module("lib.cache")
        lock_root = Path(getattr(cache_mod, "CACHE_ROOT", ".cache"))
        if not lock_root.is_absolute():
            yield True
            return
        lock_root.mkdir(parents=True, exist_ok=True)
        lock_path = lock_root / "_mini_racer_fallback.lock"
    except Exception:
        yield True
        return

    fh = None
    locked = False
    try:
        fh = open(lock_path, "w", encoding="utf-8")
        while True:
            try:
                fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                locked = True
                break
            except BlockingIOError:
                if time.monotonic() >= deadline - 1.0:
                    break
                time.sleep(0.1)
        yield locked
    finally:
        if locked and fh is not None:
            try:
                import fcntl
                fcntl.flock(fh.fileno(), fcntl.LOCK_UN)
            except Exception:
                pass
        if fh is not None:
            try:
                fh.close()
            except Exception:
                pass


def _fallback_with_basic_and_mini_lock(dimension: str, fallback: Callable[[], Any], basic_data: dict[str, Any] | None, target_code6: str):
    def _run():
        if not basic_data or not target_code6:
            return fallback()
        try:
            ds_mod = importlib.import_module("lib.data_sources")
        except Exception:
            return fallback()
        orig_fetch_basic = getattr(ds_mod, "fetch_basic", None)
        if orig_fetch_basic is None:
            return fallback()

        def _fast_fetch_basic(ti, *args, **kwargs):
            code = str(getattr(ti, "code", ti) or "").strip().upper().split(".")[0]
            if code == target_code6:
                return deepcopy(basic_data)
            return orig_fetch_basic(ti, *args, **kwargs)

        ds_mod.fetch_basic = _fast_fetch_basic
        try:
            return fallback()
        finally:
            ds_mod.fetch_basic = orig_fetch_basic

    with _mini_racer_fallback_lock(dimension, deadline=_SOURCE_DEADLINE.get()) as acquired:
        if not acquired:
            return {"_timeout": True}
        return _run()


def _bounded_enrichment(fallback, *, timeout):
    """A slow lower-priority source cannot discard already acquired evidence."""
    if timeout is None:
        try:
            return fallback()
        except Exception as exc:
            return {"error": type(exc).__name__}
    if timeout <= 0:
        return {"_timeout": True}
    output = queue.Queue(maxsize=1)
    context = copy_context()

    def work():
        try:
            output.put((True, context.run(fallback)))
        except Exception as exc:
            output.put((False, type(exc).__name__))

    # Native process lanes terminate their worker after returning this result.
    # A direct caller need not wait for an optional source's socket timeout.
    # copy_context carries request ContextVars, not process-global environment;
    # direct fallbacks must retain their explicit Settings/registry arguments.
    threading.Thread(target=work, name="uzi-native-enrichment", daemon=True).start()
    try:
        ok, value = output.get(timeout=timeout)
    except queue.Empty:
        return {"_timeout": True}
    return value if ok else {"error": value}


def prefer_dimension(
    dimension: str,
    ticker: str,
    fallback: Callable[[], dict[str, Any]],
    *,
    dependencies: dict[str, Any] | None = None,
    pipeline: bool = False,
    as_of_date: date | None = None,
    settings: Any = None,
) -> dict[str, Any]:
    """Try configured TuShare sources, retaining attempts on native fallback."""
    if dimension == "7_industry" and as_of_date is None:
        install_native_industry_priority()
    if settings is None:
        from research_system.runtime.platform.settings import Settings
        settings = Settings.from_env()
    try:
        from research_system.adapters.vendors.uzi_search_cache import install_native_search_cache_identity
        install_native_search_cache_identity()
    except Exception:
        pass
    state = {"settings": settings, "ticker": ticker, "as_of_date": as_of_date,
             "trace": [], "methods": {}, "kline_attempted": set()}
    token = _NATIVE_PRIORITY.set(state)
    try:
        if dimension == "3_macro":
            from research_system.adapters.vendors.tushare_native_rules import macro_evidence_status
            original_fallback = fallback
            fallback = lambda: macro_evidence_status(_complete_macro_growth(original_fallback(), as_of_date=as_of_date))
        if dimension == "11_governance":
            original_fallback = fallback
            fallback = lambda: _sanitize_governance_result(original_fallback())
        return _prefer_dimension(
            dimension, ticker, fallback, dependencies=dependencies, pipeline=pipeline,
            as_of_date=as_of_date, settings=settings,
        )
    finally:
        _NATIVE_PRIORITY.reset(token)


def _sanitize_governance_result(result):
    """Keep company statistics and unclassified events out of controller pledge.

    Sanitize each source before merging so two incomplete observations cannot
    manufacture an apparently complete controller ratio across providers.
    """
    from research_system.adapters.vendors.controller_pledge import sanitize_governance_pledge

    if not isinstance(result, dict):
        return result
    data = result.get("data") if isinstance(result.get("data"), dict) else result
    cleaned = sanitize_governance_pledge(data)
    if cleaned == data:
        return result
    if data is result:
        return cleaned
    updated = {**result, "data": cleaned}
    sources = result.get("field_sources")
    if isinstance(sources, dict):
        updated["field_sources"] = {
            key: value for key, value in sources.items()
            if not (str(key).split(".", 1)[0] in {"pledge", "pledges"}
                    and str(key).split(".", 1)[0] not in cleaned)
        }
    return updated


def _complete_macro_growth(result, *, as_of_date=None):
    """Add the host field inside the existing native fallback/deadline lane."""
    from research_system.adapters.vendors.tushare_native_rules import (
        MACRO_GROWTH_QUERY, macro_growth_provenance, macro_growth_signal, macro_growth_snippets,
    )
    if not isinstance(result, dict) or result.get("error") or result.get("_timeout"):
        return result
    data = result.get("data")
    if not isinstance(data, dict) or data.get("growth_momentum") not in (None, "", "—"):
        return result
    snippets = data.get("web_search_snippets")
    if not isinstance(snippets, dict):
        return result
    rows = snippets.get("growth_momentum")
    # Historical collection may use existing summaries, never today's search
    # as a reconstruction of materials available on a past date.
    if rows is None and (as_of_date is None or as_of_date == date.today()):
        if not data.get("year") or not data.get("industry"):
            return result
        try:
            search = importlib.import_module("lib.web_search").search_trusted
            rows = search(MACRO_GROWTH_QUERY.format(year=data["year"], industry=data["industry"]),
                          dim_key="3_macro", max_results=4)
        except Exception as exc:
            return {**result, "_source_trace": list(result.get("_source_trace") or []) + [{
                "provider_id": "macro_growth_web_search", "status": "provider_unavailable",
                "error_type": type(exc).__name__}]}
    if rows is None:
        return result
    consumed = macro_growth_snippets(rows)
    growth = macro_growth_signal(consumed)
    updated = {**result, "data": {**data, "web_search_snippets": {**snippets, "growth_momentum": consumed}}}
    if growth is not None:
        updated["data"]["growth_momentum"] = growth
        updated["field_sources"] = {**(result.get("field_sources") or {}),
            "growth_momentum": {"provider": str(result.get("source") or "web_search:ddgs"),
                **macro_growth_provenance(source_interface=str(result.get("source") or "web_search:ddgs"))}}
    return updated


def _complete_chain_client_concentration(result, ticker, *, as_of_date=None):
    """Enrich 5_chain.client_concentration from PIT-visible CNINFO annual report."""
    import re
    if not isinstance(result, dict) or result.get("error") or result.get("_timeout"):
        return result
    data = result.get("data")
    if not isinstance(data, dict):
        return result
    if str(data.get("client_concentration") or "").strip() not in ("", "—", "N/A"):
        return result
    raw = str(ticker or "").strip().upper()
    if not re.fullmatch(r"(?:[03648]\d{5}|920\d{3})(?:\.(?:SH|SZ|BJ))?", raw):
        return result
    from research_system.adapters.vendors.cninfo_annual_report import fetch_latest_annual_report
    try:
        report = fetch_latest_annual_report(ticker, as_of_date=as_of_date)
    except Exception as exc:
        return {
            **result,
            "_source_trace": list(result.get("_source_trace") or []) + [{
                "provider_id": "cninfo_annual_report_chain", "source_id": "cninfo",
                "status": "provider_unavailable", "error_type": type(exc).__name__,
            }],
        }
    cc = (report or {}).get("client_concentration")
    if not cc or cc.get("top5_sales_ratio_pct") is None:
        return result
    merged = deepcopy(data)
    top5_pct = cc["top5_sales_ratio_pct"]
    top5_amt = cc.get("top5_sales_amount_yuan")
    top1_pct = cc.get("top1_sales_ratio_pct")
    rel_pct = cc.get("related_party_sales_ratio_pct")
    year_label = f"{report.get('report_year')}年报" if report.get("report_year") else "年报"
    parts = [f"{year_label}前五名客户销售占比 {top5_pct:.2f}%"]
    if top5_amt is not None:
        parts.append(f"合计 {top5_amt / 1e8:.2f}亿元")
    if top1_pct is not None:
        parts.append(f"第一大客户 {top1_pct:.2f}%")
    if rel_pct is not None:
        parts.append(f"关联方 {rel_pct:.2f}%")
    merged["client_concentration"] = "（".join([parts[0], "，".join(parts[1:]) + "）"]) if len(parts) > 1 else parts[0]
    merged["client_concentration_detail"] = {
        **cc,
        "report_title": report.get("title"),
        "report_year": report.get("report_year"),
        "published_at": report.get("published_at"),
        "url": report.get("url"),
    }
    sources = dict(result.get("field_sources") or {})
    sources["client_concentration"] = {
        "provider": "cninfo_annual_report_chain",
        "origin": "direct",
        "report_title": report.get("title"),
        "published_at": report.get("published_at"),
        "page": cc.get("page"),
        "url": report.get("url"),
    }
    return {
        **result,
        "data": merged,
        "field_sources": sources,
        "_source_trace": list(result.get("_source_trace") or []) + [{
            "provider_id": "cninfo_annual_report_chain", "source_id": "cninfo",
            "status": "available", "report_title": report.get("title"),
            "published_at": report.get("published_at"),
        }],
    }


def _complete_events_recent_news(result, ticker, *, as_of_date=None, dependencies=None):
    """Fill 15_events.recent_news via compliant search APIs (Exa/Tavily) when TuShare news is absent."""
    import os
    from datetime import timedelta
    if not isinstance(result, dict) or result.get("error") or result.get("_timeout"):
        return result
    data = result.get("data")
    if not isinstance(data, dict) or data.get("recent_news"):
        return result
    from research_system.adapters.vendors.unified_web_search import (
        configured_compliant_providers,
        unified_search,
    )
    from research_system.adapters.vendors.uzi_web_search_adapter import TRUSTED_DOMAINS_BY_DIM

    providers = configured_compliant_providers()
    if not providers:
        return result
    code6 = str(ticker or "").strip().upper().split(".")[0]
    company_name = ""
    for dep_key in ("0_basic", "basic", "market"):
        dep = dependencies.get(dep_key) if isinstance(dependencies, dict) else None
        if isinstance(dep, dict):
            nested = dep.get("data") if isinstance(dep.get("data"), dict) else dep
            cand = str(nested.get("name") or nested.get("security_name") or "").strip()
            if cand:
                company_name = cand
                break
    query_subject = f"{company_name} {code6}".strip() if company_name else code6
    target = as_of_date or date.today()
    start_day = target - timedelta(days=30)

    # Prefer Exa for news when available because Exa provides explicit publishedDate timestamps
    # needed for strict PIT filtering; fall back to configured order otherwise.
    reply = unified_search(
        f"{query_subject} 公告 业绩 订单 最新动态",
        domains=TRUSTED_DOMAINS_BY_DIM.get("events", ()),
        start_date=start_day.isoformat(),
        end_date=target.isoformat(),
        max_results=8,
        allow_ddgs_fallback=False,
        prefer_provider="exa",
    )

    if reply["status"] != "ok" or not reply["results"]:
        return result

    news_rows = []
    for row in reply["results"]:
        title = str(row.get("title") or "").strip()
        if not title:
            continue
        pub_raw = str(row.get("published_at") or "").strip()
        pub_day = pub_raw[:10] if len(pub_raw) >= 10 and pub_raw[:4].isdigit() else ""
        if as_of_date is not None:
            # Strict PIT: require verified publication date <= target in historical mode.
            if not pub_day or pub_day > target.isoformat() or pub_day < start_day.isoformat():
                continue
        elif pub_day and pub_day > target.isoformat():
            continue
        news_rows.append({
            "date": pub_day or target.isoformat(),
            "title": title[:120],
            "body": str(row.get("body") or "")[:400],
            "url": str(row.get("url") or ""),
            "source": f"unified_search:{reply['provider']}",
        })
    if not news_rows:
        return result

    merged = deepcopy(data)
    merged["recent_news"] = news_rows[:10]
    merged["news_count"] = len(news_rows)
    merged["recent_news_label"] = f"{len(news_rows)} 条已取得新闻（{reply['provider']}）"
    # Rebuild timeline merging notices + news
    combined = {}
    for item in list(merged.get("recent_notices") or []) + news_rows:
        if not isinstance(item, dict):
            continue
        t = str(item.get("title") or "").strip()[:80]
        if t and t not in combined:
            combined[t] = {"date": str(item.get("date") or "")[:10] or "—", "title": t[:70]}
    if combined:
        ordered = sorted(combined.values(), key=lambda x: x["date"], reverse=True)
        merged["event_timeline"] = [f"{item['date']} · {item['title']}" for item in ordered[:30]]
    sources = dict(result.get("field_sources") or {})
    sources["recent_news"] = {
        "provider": f"unified_search:{reply['provider']}",
        "origin": "direct",
        "source_interface": f"{reply['provider']}.search",
        "window": {"start": start_day.isoformat(), "end": target.isoformat()},
    }
    return {
        **result,
        "data": merged,
        "field_sources": sources,
        "_source_trace": list(result.get("_source_trace") or []) + [{
            "provider_id": f"unified_search_events_news:{reply['provider']}",
            "source_id": reply["provider"],
            "status": "available",
            "count": len(news_rows),
        }],
    }


def _complete_events_disclosures(result, ticker, *, as_of_date=None, dependencies=None):
    """Enrich A-share 15_events disclosures via orgId-verified CNINFO when absent."""
    import re
    if not isinstance(result, dict) or result.get("error") or result.get("_timeout"):
        return result
    raw = str(ticker or "").strip().upper()
    if not re.fullmatch(r"(?:[03648]\d{5}|920\d{3})(?:\.(?:SH|SZ|BJ))?", raw):
        return result
    data = result.get("data")
    if not isinstance(data, dict):
        return result
    coverage = data.get("events_query_coverage")
    has_verified = isinstance(coverage, dict) and coverage.get("catalog_complete") is True
    disclosures_count = data.get("disclosures_count")
    if has_verified or (isinstance(disclosures_count, int) and disclosures_count > 0):
        return _complete_events_recent_news(result, ticker, as_of_date=as_of_date, dependencies=dependencies)
    from research_system.adapters.vendors.akshare_events_adapter import AkShareEventsAdapter
    try:
        cninfo = AkShareEventsAdapter().get_events_snapshot(symbol=ticker, as_of_date=as_of_date)
    except Exception as exc:
        return {
            **result,
            "_source_trace": list(result.get("_source_trace") or []) + [{
                "provider_id": "cninfo_events", "source_id": "cninfo",
                "status": "provider_unavailable", "error_type": type(exc).__name__,
            }],
        }
    merged = deepcopy(data)
    for key in (
        "recent_notices", "disclosures_count", "catalyst", "warnings",
        "events_query_coverage", "event_notices", "event_keywords", "event_evidence_scope",
    ):
        if key in cninfo:
            merged[key] = deepcopy(cninfo[key])
    # Rebuild event_timeline combining CNINFO disclosures + any already-collected news.
    combined = {}
    for row in list(cninfo.get("recent_notices") or []) + list(merged.get("recent_news") or []):
        if not isinstance(row, dict) or "error" in row:
            continue
        title = str(row.get("title") or "").strip()[:80]
        if title and title not in combined:
            combined[title] = {
                "date": str(row.get("date") or "")[:10] or "—",
                "title": title[:70],
            }
    if combined:
        ordered = sorted(combined.values(), key=lambda x: x["date"], reverse=True)
        merged["event_timeline"] = [f"{item['date']} · {item['title']}" for item in ordered[:30]]
    elif "event_timeline" in cninfo:
        merged["event_timeline"] = list(cninfo["event_timeline"])
    sources = dict(result.get("field_sources") or {})
    for key in ("recent_notices", "disclosures_count", "event_timeline", "events_query_coverage"):
        if key in merged:
            sources[key] = "cninfo_events"
    for key in ("catalyst", "warnings"):
        if key in merged:
            sources[key] = {
                "provider": "cninfo_events", "origin": "derived",
                "source_interface": "cninfo.hisAnnouncement",
                "source_fields": ["announcementTitle", "announcementTime"],
                "method": "pinned UZI disclosure-title keyword heuristic; first 20 observed notices",
                "hypothesis": True,
                "absence_scope": "no matching title in top-20 observed disclosures, not proof of no company event/risk",
            }
    enriched = {
        **result,
        "data": merged,
        "field_sources": sources,
        "_source_trace": list(result.get("_source_trace") or []) + [{
            "provider_id": "cninfo_events", "source_id": "cninfo",
            "status": "available", "count": cninfo.get("disclosures_count", 0),
        }],
    }
    return _complete_events_recent_news(enriched, ticker, as_of_date=as_of_date, dependencies=dependencies)


def _prefer_dimension(dimension, ticker, fallback, *, dependencies, pipeline, as_of_date, settings):
    from research_system.adapters.vendors.tushare_dimension_router import (
        collect_preferred_dimension,
    )

    state = _NATIVE_PRIORITY.get()
    trace = state["trace"]
    started = time.monotonic()
    preferred_elapsed_ms = 0.0
    pre_enricher_elapsed_ms = 0.0
    fallback_elapsed_ms = 0.0
    post_enricher_elapsed_ms = 0.0
    preferred_t0 = time.monotonic()
    try:
        preferred = collect_preferred_dimension(
            dimension, ticker, dependencies=dependencies, trace=trace,
            as_of_date=as_of_date, settings=settings,
        )
        if preferred is not None and not isinstance(preferred, dict):
            raise TypeError("preferred dimension must return a dictionary or None")
        if dimension == "11_governance":
            preferred = _sanitize_governance_result(preferred)
    except Exception as exc:
        # Exception messages may contain request URLs or credentials. The
        # endpoint router owns detailed, sanitized individual-source attempts.
        trace.append({
            "provider_id": "tushare_dimension_router", "status": "error",
            "error_type": type(exc).__name__,
        })
        preferred = None
    preferred_elapsed_ms = round((time.monotonic() - preferred_t0) * 1000.0, 1)

    if dimension == "2_kline":
        state["kline_attempted"].update(
            row["source_id"] for row in trace
            if row.get("source_id") in {"tushare_proxy", "tushare"}
            and row.get("status") != "not_supported"
        )

    # Reuse Wave 1's already-collected 0_basic inside ds.fetch_basic so native
    # fetchers (e.g. fetch_trap_signals / fetch_events / fetch_peers / fetch_materials)
    # never trigger a 59-page (~160s) full-market spot scan just to resolve company name.
    basic_dep = dependencies.get("0_basic") if isinstance(dependencies, dict) else None
    basic_data = basic_dep.get("data") if isinstance(basic_dep, dict) and isinstance(basic_dep.get("data"), dict) else None
    target_code6 = str(ticker or "").strip().upper().split(".")[0]

    def _fallback_with_cached_basic():
        return _fallback_with_basic_and_mini_lock(dimension, fallback, basic_data, target_code6)

    if preferred is None:
        if dimension == "15_events" and (pipeline or _SOURCE_DEADLINE.get() is not None):
            # Prefer fast orgId-verified CNINFO + Exa news (~4s) before slow native
            # fetch_events.py (which may stall >120s on ak.stock_news_em/news_providers).
            seed = _complete_events_disclosures(
                {"data": {}, "source": "cninfo_events", "field_sources": {}, "_source_trace": []},
                ticker, as_of_date=as_of_date, dependencies=dependencies,
            )
            seed_data = seed.get("data") if isinstance(seed, dict) and isinstance(seed.get("data"), dict) else {}
            if seed_data.get("disclosures_count") is not None:
                try:
                    from research_system.market_data.native_field_contracts import native_field_quality
                    if native_field_quality("15_events", {"raw": seed_data})["quality"] == "full":
                        result = seed
                    else:
                        result = _fallback_with_cached_basic()
                except Exception:
                    result = _fallback_with_cached_basic()
            else:
                result = _fallback_with_cached_basic()
        else:
            result = _fallback_with_cached_basic()
    else:
        if dimension == "3_macro":
            from research_system.adapters.vendors.tushare_native_rules import macro_evidence_status
            preferred = macro_evidence_status(preferred)
        result = preferred
    pre_t0 = time.monotonic()
    if dimension == "7_industry" and preferred is not None:
        # Search while budget remains; the slower CNInfo fallback then fills
        # other fields without overwriting the per-field evidence decisions.
        from research_system.adapters.vendors.uzi_industry_evidence import complete_industry_result
        result = complete_industry_result(result, as_of_date=as_of_date,
                                          deadline=_SOURCE_DEADLINE.get())
        preferred = result
    if dimension == "8_materials" and preferred is not None:
        # Acquire disclosures before slow native price fallbacks consume the
        # scheduler budget. The completion marker prevents a second lookup.
        from research_system.adapters.vendors.uzi_material_cost_evidence import complete_materials_result
        result = complete_materials_result(result, ticker, as_of_date=as_of_date,
            settings=settings, deadline=_SOURCE_DEADLINE.get())
        preferred = result
    if dimension == "9_futures" and preferred is not None:
        from research_system.adapters.vendors.uzi_futures_inventory import complete_futures_inventory_result
        result = complete_futures_inventory_result(result, as_of_date=as_of_date, deadline=_SOURCE_DEADLINE.get())
        preferred = result
    if dimension == "5_chain" and preferred is not None:
        result = _complete_chain_client_concentration(result, ticker, as_of_date=as_of_date)
        preferred = result
    if dimension == "14_moat" and preferred is not None:
        from research_system.adapters.vendors.moat_annual_report_policy import complete_moat_from_annual_report
        result = complete_moat_from_annual_report(result, ticker, as_of_date=as_of_date)
        preferred = result
    if dimension == "15_events" and preferred is not None:
        result = _complete_events_disclosures(result, ticker, as_of_date=as_of_date, dependencies=dependencies)
        preferred = result
    pre_enricher_elapsed_ms = round((time.monotonic() - pre_t0) * 1000.0, 1)

    # Skip slow native fallback (which may scan 59 pages of ak.stock_zh_a_spot_em)
    # whenever preferred + host enrichers already satisfy the full dimension contract.
    needs_native_enrichment = False
    if preferred is not None and (preferred.get("_pipeline") or {}).get("quality") == "partial":
        needs_native_enrichment = True
        try:
            from research_system.market_data.native_field_contracts import native_field_quality
            pref_data = preferred.get("data") if isinstance(preferred.get("data"), dict) else {}
            if pref_data and native_field_quality(dimension, {"raw": pref_data})["quality"] == "full":
                needs_native_enrichment = False
        except Exception:
            pass

    if needs_native_enrichment:
        from research_system.adapters.vendors.uzi_request_timeout import remaining_request_budget
        deadline = _SOURCE_DEADLINE.get()
        # Reserve enough margin before the hard worker SIGKILL so already-acquired
        # preferred evidence is never discarded by a slow optional native fallback.
        if deadline is None:
            timeout = None
        else:
            rem = deadline - time.monotonic()
            margin = 10.0 if rem > 15.0 else 0.1
            timeout = rem - margin
        request_remaining = remaining_request_budget()
        if request_remaining is not None:
            req_margin = 0.5 if request_remaining > 2.0 else 0.1
            req_budget = request_remaining - req_margin
            timeout = req_budget if timeout is None else min(timeout, req_budget)
        fb_t0 = time.monotonic()
        native = _bounded_enrichment(_fallback_with_cached_basic, timeout=timeout)
        fallback_elapsed_ms = round((time.monotonic() - fb_t0) * 1000.0, 1)
        result = _merge_native_missing(preferred, native)
    if not isinstance(result, dict):
        return result
    post_t0 = time.monotonic()
    if dimension == "11_governance":
        result = _sanitize_governance_result(result)
    if dimension == "8_materials":
        from research_system.adapters.vendors.uzi_material_cost_evidence import complete_materials_result
        result = complete_materials_result(result, ticker, as_of_date=as_of_date,
            settings=settings, deadline=_SOURCE_DEADLINE.get())
    if dimension == "7_industry":
        from research_system.adapters.vendors.uzi_industry_evidence import complete_industry_result
        result = complete_industry_result(result, as_of_date=as_of_date,
                                          deadline=_SOURCE_DEADLINE.get())
        observation = state.get("industry_cninfo_observation")
        if observation:
            from research_system.adapters.vendors.tushare_dimension_router import has_data
            data = dict(result.get("data") or {})
            sources = dict(result.get("field_sources") or {})
            acquired = observation["metrics"]
            if acquired and (not has_data(data.get("cninfo_metrics")) or data.get("cninfo_metrics") == acquired):
                data["cninfo_metrics"] = deepcopy(acquired)
                sources["cninfo_metrics"] = deepcopy(observation["source"])
                for key in acquired:
                    sources["cninfo_metrics." + key] = deepcopy(observation["source"])
            result = {**result, "data": data, "field_sources": sources,
                      "_source_trace": list(result.get("_source_trace") or []) + observation["trace"]}
    if dimension == "3_macro":
        from research_system.adapters.vendors.tushare_native_rules import macro_evidence_status
        # Each source was checked before merging. Rechecking merged snippets
        # could invalidate an earlier provider value with a lower empty group.
        result = macro_evidence_status(result, check_material=False)
    if dimension == "9_futures":
        from research_system.adapters.vendors.uzi_futures_inventory import complete_futures_inventory_result
        result = complete_futures_inventory_result(result, as_of_date=as_of_date, deadline=_SOURCE_DEADLINE.get())
    if dimension == "12_capital_flow" and any(
        key in (result.get("data") or {}) for key in ("main_fund_flow_20d", "recent_flows", "money_flow")
    ):
        from research_system.adapters.vendors.main_fund_flow import normalize_main_fund_flow
        result = {**result, "data": normalize_main_fund_flow(result.get("data") or {}, as_of_date=as_of_date)}
    if dimension == "5_chain":
        result = _complete_chain_client_concentration(result, ticker, as_of_date=as_of_date)
    if dimension == "14_moat":
        from research_system.adapters.vendors.moat_annual_report_policy import complete_moat_from_annual_report
        result = complete_moat_from_annual_report(result, ticker, as_of_date=as_of_date)
    if dimension == "15_events":
        result = _complete_events_disclosures(result, ticker, as_of_date=as_of_date, dependencies=dependencies)
    if dimension == "18_trap":
        from research_system.adapters.vendors.trap_signals_policy import normalize_trap_result
        result = normalize_trap_result(result, as_of_date=as_of_date)
    if pipeline and (preferred is not None or dimension in {"11_governance", "15_events"} or (
        dimension == "3_macro" and "growth_momentum" in (result.get("data") or {})
    ) or (
        dimension == "8_materials" and (result.get("data") or {}).get("material_cost_evidence_policy")
    ) or (
        dimension == "9_futures" and (result.get("data") or {}).get("inventory_policy")
    )):
        result = _pipeline_envelope(dimension, result, started=started)
        if dimension == "3_macro":
            result = macro_evidence_status(result, check_material=False)
    post_enricher_elapsed_ms = round((time.monotonic() - post_t0) * 1000.0, 1)
    deadline_val = _SOURCE_DEADLINE.get()
    remaining_s = round(float(deadline_val) - time.monotonic(), 2) if deadline_val is not None else None
    total_elapsed_ms = round((time.monotonic() - started) * 1000.0, 1)
    existing = result.get("_source_trace")
    merged_trace = (
        trace + [row for row in (existing if isinstance(existing, list) else []) if row not in trace]
        if trace
        else (existing if isinstance(existing, list) else [])
    )
    wave_timing = {
        "dimension": dimension,
        "symbol": str(ticker or ""),
        "total_elapsed_ms": total_elapsed_ms,
        "preferred_elapsed_ms": preferred_elapsed_ms,
        "pre_enricher_elapsed_ms": pre_enricher_elapsed_ms,
        "fallback_elapsed_ms": fallback_elapsed_ms,
        "post_enricher_elapsed_ms": post_enricher_elapsed_ms,
        **({"wave_deadline_remaining_s": remaining_s} if remaining_s is not None else {}),
        "sources": [
            {
                "source_id": row.get("source_id") or row.get("provider_id"),
                "status": row.get("status"),
                **({"elapsed_ms": row["elapsed_ms"]} if "elapsed_ms" in row else {}),
            }
            for row in merged_trace
            if isinstance(row, dict)
        ],
    }
    result = dict(result)
    result["_wave_timing"] = wave_timing
    _WAVE_TIMING_LOGGER.info(
        "wave_dimension_timing dim=%s symbol=%s total_ms=%.1f preferred_ms=%.1f pre_ms=%.1f fb_ms=%.1f post_ms=%.1f deadline_rem_s=%s",
        dimension,
        ticker,
        total_elapsed_ms,
        preferred_elapsed_ms,
        pre_enricher_elapsed_ms,
        fallback_elapsed_ms,
        post_enricher_elapsed_ms,
        remaining_s,
    )
    if trace:
        # Successful routers can already include the same attempts. Preserve
        # their authoritative trace without duplicating it at each boundary.
        result["_source_trace"] = merged_trace
    return result


def run_preferred_dimension(dimension, ticker, fallback, *, as_of_date=None, settings=None, dependencies=None):
    """Shared historical/direct skill entry, using the same merge policy."""
    return prefer_dimension(
        dimension, ticker, fallback, as_of_date=as_of_date,
        settings=settings, dependencies=dependencies,
    )


def _merge_native_missing(preferred: dict[str, Any], native: Any) -> dict[str, Any]:
    failed = isinstance(native, dict) and (
        native.get("error") or native.get("_timeout")
        or (native.get("_pipeline") or {}).get("error")
    )
    if not isinstance(native, dict) or failed:
        result = dict(preferred)
        if failed:
            # Never carry native exception messages into a successful result.
            result["_native_fallback_status"] = "timeout" if native.get("_timeout") else "error"
            result["_source_trace"] = list(result.get("_source_trace") or []) + [{
                "provider_id": "native_fallback", "status": result["_native_fallback_status"],
            }]
        return result
    primary = dict(preferred.get("_source") or {})
    lower = dict(native.get("_source") or {})
    primary_id = str(primary.get("provider_id") or preferred.get("source") or "unknown")
    lower_id = str(lower.get("provider_id") or native.get("source") or "native")
    provenance = dict(preferred.get("field_sources") or {})
    lower_data = native.get("data") if isinstance(native.get("data"), dict) else {
        key: value for key, value in native.items()
        if not key.startswith("_") and key not in {"source", "fallback", "error", "ticker", "market", "field_sources"}
    }
    if preferred.get("_valuation_source_policy"):
        from research_system.adapters.vendors.uzi_valuation_sources import INDUSTRY_OBSERVATION
        # This field has already exhausted its declared source chain. The old
        # native/backfill fallback can produce a market mean or an undated PE;
        # it must neither fill a failed industry observation nor mix its basis.
        lower_data = {key: value for key, value in lower_data.items() if key not in INDUSTRY_OBSERVATION}
    from research_system.adapters.vendors.provider_execution import observation_conflicts
    if observation_conflicts(preferred.get("data") or {}, lower_data):
        return preferred

    def empty(value):
        from research_system.adapters.vendors.tushare_dimension_router import has_data
        return not has_data(value)

    from research_system.adapters.vendors.main_fund_flow import normalize_main_fund_flow, select_main_flow_observation
    first_data, lower_data = select_main_flow_observation(
        preferred.get("data") or {}, normalize_main_fund_flow(lower_data),
    )
    has_institutional_policy = bool((first_data.get("capital_flow_coverage") or {}).get("institutional_history", {}).get("policy"))
    from research_system.adapters.vendors.tushare_margin import GROUP as margin_fields
    has_margin_policy = "margin_coverage" in first_data
    from research_system.adapters.vendors.holder_count_history import GROUP as holder_fields
    has_holder_policy = "holder_count_coverage" in first_data
    controller_fields = {"pledge", "pledges", "controller", "actual_controller", "controller_pledge_coverage"}
    has_controller_policy = "controller_pledge_coverage" in first_data or "controller_pledge_coverage" in lower_data
    lower_controller = has_controller_policy and empty(first_data.get("pledge")) and not empty(lower_data.get("pledge"))
    from research_system.adapters.vendors.chairman_disclosures import GROUP as chairman_fields
    has_chairman_policy = "chairman_coverage" in first_data or "chairman_coverage" in lower_data
    lower_chairman = empty(first_data.get("chairman_turnover")) and not empty(lower_data.get("chairman_turnover"))
    insider_fields = {"insider_trades_1y", "insider", "insider_trades_coverage"}
    has_insider_policy = (first_data.get("insider_trades_coverage") or {}).get("query_status") == "success"

    def merge(first, second, path):
        if has_insider_policy and path in insider_fields:
            # Executive-only TuShare observation (including verified empty [])
            # must not be overwritten by unfiltered lower-source shareholder rows.
            return deepcopy(first)
        if has_institutional_policy and path in {"institutional_history", "institutional_fund_holdings", "capital_flow_coverage.institutional_history"}:
            # Fund-only history must not acquire native placeholder QFII/social
            # security zero arrays or another endpoint's coverage diagnostics.
            return deepcopy(first)
        if has_holder_policy and path in holder_fields:
            # Pinned native rows/first-last labels have not passed the stock,
            # announcement and consecutive-quarter checks used by this policy.
            return deepcopy(first)
        if has_margin_policy and path in margin_fields:
            # Never overwrite disclosed target-stock rows or their trend with
            # the pinned native all-market latest-day slice/"近5日" placeholder.
            return deepcopy(first)
        if has_chairman_policy and path in chairman_fields:
            value = second if lower_chairman else first
            if not empty(value):
                provenance[path] = ((native.get("field_sources") or {}).get(path, lower_id)
                                    if lower_chairman else provenance.get(path, primary_id))
            return deepcopy(value)
        if has_controller_policy and path in controller_fields:
            # A ratio, its numerator/denominator and coverage statement must
            # belong to one source observation, including the no-data state.
            use_lower = lower_controller
            value = second if use_lower else first
            if not empty(value):
                provenance[path] = ((native.get("field_sources") or {}).get(path, lower_id)
                                    if use_lower else provenance.get(path, primary_id))
            return deepcopy(value)
        if empty(first) and isinstance(second, dict):
            first = {}
        if isinstance(first, dict) and empty(second):
            second = {}
        if isinstance(first, dict) and isinstance(second, dict):
            return {key: merge(first.get(key), second.get(key), f"{path}.{key}" if path else key)
                    for key in dict.fromkeys([*first, *second])}
        # Lists are evidence series with source-specific row keys; selecting
        # one whole series avoids silently mixing periods or double-counting.
        use_lower = empty(first) and not empty(second)
        value = second if use_lower else first
        if not empty(value):
            if use_lower:
                provenance[path] = (native.get("field_sources") or {}).get(path, lower_id)
            else:
                provenance.setdefault(path, primary_id)
        return deepcopy(value)

    merged_data = merge(first_data, lower_data or {}, "")
    if "fund_details_by_code" in merged_data:
        from research_system.adapters.vendors.tushare_fund_holders_enrichment import finalize_fund_holders
        merged_data = finalize_fund_holders(merged_data)
    traces = list(preferred.get("_source_trace") or [])
    traces.extend(row for row in list(native.get("_source_trace") or []) if row not in traces)
    result = {**preferred, "data": merged_data, "field_sources": provenance}
    if traces:
        result["_source_trace"] = traces
    return result


def _pipeline_envelope(dimension: str, preferred: dict[str, Any], *, started: float) -> dict[str, Any]:
    from lib.pipeline.fetchers.registry import get_fetcher
    from lib.pipeline.schema import DimResult
    from lib.pipeline.validators import normalize_data, validate_result

    fetcher = get_fetcher(dimension)
    if fetcher is None:
        return preferred
    raw_input = preferred.get("data") or {}
    normalized = normalize_data(
        raw_input, keep_zero_fields=fetcher.keep_zero_fields,
    )
    top_level = fetcher.extract_top_level(normalized)
    result = validate_result(DimResult(
        dim_key=dimension,
        data={key: value for key, value in normalized.items() if key not in top_level},
        source=str(preferred.get("source") or "unknown"),
        top_level_fields=top_level,
        latency_ms=int((time.monotonic() - started) * 1000),
        fetched_at=time.time(),
    ), fetcher.spec)
    # Restore explicitly verified-empty lists AFTER validate_result() (which calls
    # normalize_data() again and turns [] into None, breaking query-proof contracts).
    _verified_list_fields = {
        "16_lhb": ("lhb_records", "matched_youzi"),
        "11_governance": ("insider_trades_1y",),
        "15_events": ("catalyst", "warnings", "event_timeline"),
        "18_trap": ("pump_dump_signals", "warning_flags"),
    }
    for key in _verified_list_fields.get(dimension, ()):
        if isinstance(raw_input.get(key), list) and not raw_input[key] and result.data.get(key) is None:
            result.data[key] = []
    # Native validation must not discard endpoint identity or field provenance.
    return {**preferred, **result.to_dict()}


def run_pipeline_dimension(target, dimension, ticker, raw_context=None, *, cached_basic=None):
    """Pickle-safe process target with the unchanged native job as fallback."""
    fallback_output = None

    def fallback():
        nonlocal fallback_output
        fallback_output = target(dimension, ticker, raw_context)
        return fallback_output[1]

    deps = raw_context
    if cached_basic is not None:
        if isinstance(deps, dict):
            deps = {"0_basic": cached_basic, **deps}
        else:
            deps = {"0_basic": cached_basic}

    result = prefer_dimension(
        dimension, str(ticker), fallback, dependencies=deps, pipeline=True,
    )
    top_level = (result.get("_pipeline") or {}).get("top_level_fields")
    if top_level is None:
        top_level = fallback_output[2] if fallback_output is not None else {}
    return dimension, result, top_level


def legacy_collection_with_priority(native, ticker, *, max_workers, resume):
    """Clone only this collection's globals; concurrent native calls are intact."""
    from concurrent.futures import ThreadPoolExecutor, as_completed

    native_fn = native.collect_raw_data
    if not isinstance(native_fn, FunctionType):
        # Alternate host collectors (including injected test doubles) own their
        # own leaves and do not expose the pinned function's global boundary.
        return native_fn(ticker, max_workers=max_workers, resume=resume)
    namespace = dict(native_fn.__globals__)
    dimensions = {module: key for module, key, _ in native.FETCHER_MAP}
    dimensions.update(fetch_fund_holders="6_fund_holders", fetch_similar_stocks="similar_stocks")
    args_fn_by_mod = {module: args_fn for module, _, args_fn in native.FETCHER_MAP}
    bonus_results = {}
    cached_basic: dict[str, Any] = {}

    def invoke(module, args, kwargs=None):
        kwargs = dict(kwargs or {})

        def fallback():
            if module in ("fetch_fund_holders", "fetch_similar_stocks"):
                return importlib.import_module(module).main(*args, **kwargs)
            return native.run_fetcher(module, args)

        deps = {"0_basic": cached_basic["value"]} if module != "fetch_basic" and "value" in cached_basic else None
        result = prefer_dimension(dimensions[module], ticker, fallback, dependencies=deps)
        if module == "fetch_basic" and isinstance(result, dict) and result.get("data"):
            cached_basic["value"] = result
        if module in ("fetch_fund_holders", "fetch_similar_stocks") and result.get("_source_trace"):
            field = "fund_managers" if module == "fetch_fund_holders" else "similar_stocks"
            bonus_results[field] = deepcopy(result)
        return result

    runner_mod = importlib.import_module("lib.pipeline.process_runner")

    def scoped_run_process_jobs(jobs, *, max_workers=6, overall_timeout=300.0, on_outcome=None):
        jobs = list(jobs)
        if not jobs:
            return []

        def run_one(job):
            if job.target is getattr(native, "_fetch_job", None):
                mod_name, job_ticker, dims_snapshot = job.args
                args = args_fn_by_mod[mod_name](job_ticker, dims_snapshot)
                return runner_mod.ProcessOutcome(key=job.key, value=invoke(mod_name, args))
            if job.target is getattr(native, "_fund_holders_job", None):
                res = invoke("fetch_fund_holders", job.args, {"limit": None})
                val = (res.get("data") or {}).get("fund_managers", []) if isinstance(res, dict) else []
                return runner_mod.ProcessOutcome(key=job.key, value={"value": val, "error": res.get("error") if isinstance(res, dict) else None})
            if job.target is getattr(native, "_similar_stocks_job", None):
                res = invoke("fetch_similar_stocks", job.args, {"top_n": 4})
                val = (res.get("data") or {}).get("similar_stocks", []) if isinstance(res, dict) else []
                return runner_mod.ProcessOutcome(key=job.key, value={"value": val, "error": res.get("error") if isinstance(res, dict) else None})
            try:
                return runner_mod.ProcessOutcome(key=job.key, value=job.target(*job.args, **job.kwargs))
            except Exception as exc:
                return runner_mod.ProcessOutcome(key=job.key, error=f"{type(exc).__name__}: {exc}")

        outcomes = []
        with ThreadPoolExecutor(max_workers=max(int(max_workers), 1)) as pool:
            futures = [pool.submit(run_one, job) for job in jobs]
            for fut in as_completed(futures):
                outcome = fut.result()
                outcomes.append(outcome)
                if on_outcome is not None:
                    on_outcome(outcome)
        return outcomes

    proxies = {}
    runner_proxy = ModuleType(runner_mod.__name__)
    runner_proxy.__dict__.update(vars(runner_mod))
    runner_proxy.run_process_jobs = scoped_run_process_jobs
    proxies["lib.pipeline.process_runner"] = runner_proxy
    for name in ("fetch_fund_holders", "fetch_similar_stocks"):
        proxy = ModuleType(name)
        proxy.__dict__.update(vars(importlib.import_module(name)))
        proxy.main = lambda *args, _name=name, **kwargs: invoke(_name, args, kwargs)
        proxies[name] = proxy

    def scoped_import(name, globals=None, locals=None, fromlist=(), level=0):
        if level == 0 and name in proxies:
            return proxies[name]
        return builtins.__import__(name, globals, locals, fromlist, level)

    namespace["run_fetcher"] = invoke
    namespace["__builtins__"] = {**vars(builtins), "__import__": scoped_import}
    bound = FunctionType(native_fn.__code__, namespace, native_fn.__name__, native_fn.__defaults__, native_fn.__closure__)
    bound.__kwdefaults__ = native_fn.__kwdefaults__
    raw = bound(ticker, max_workers=max_workers, resume=resume)
    if bonus_results and isinstance(raw, dict):
        raw["_uzi_bonus_results"] = {**raw.get("_uzi_bonus_results", {}), **bonus_results}
    return raw
