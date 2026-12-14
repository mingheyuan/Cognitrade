from __future__ import annotations

from dataclasses import dataclass, field
import math
import queue
import threading
from contextvars import copy_context
from typing import Any, Callable, Literal

from research_system.adapters.vendors.provider_registry import ProviderSpec


DataAvailability = Literal[
    "available",
    "no_data",
    "provider_unavailable",
    "rate_limited",
    "parse_failed",
]


@dataclass(frozen=True)
class ProviderExecution:
    facts: dict[str, Any]
    provider: ProviderSpec | None
    chain_position: int | None
    trace: list[dict[str, Any]]
    availability: DataAvailability
    field_sources: dict[str, Any] = field(default_factory=dict)

    @property
    def contributing_provider_ids(self) -> set[str]:
        return {str(value.get("provider") or value.get("provider_id")) if isinstance(value, dict) else str(value)
                for value in self.field_sources.values()}

    @property
    def fallback_applied(self) -> bool:
        if self.provider is None:
            return False
        return (self.chain_position is not None and self.chain_position > 0) or any(
            source != self.provider.provider_id for source in self.contributing_provider_ids
        )


def execute_provider_chain(
    *,
    providers: list[ProviderSpec],
    loaders: dict[str, Callable[[], dict[str, Any]]],
    merge_preferred: bool = False,
    bounded_loaders: bool = False,
    continue_after: frozenset[str] = frozenset(),
    skip_if: Callable[[ProviderSpec, dict[str, Any]], bool] | None = None,
) -> ProviderExecution:
    """Keep legacy failover; optionally retain fields from preferred endpoints."""

    merge_preferred = merge_preferred and (bool(continue_after) or any(p.source_id in {"tushare_proxy", "tushare"} for p in providers))
    trace: list[dict[str, Any]] = []
    accumulated: dict[str, Any] = {}
    field_sources: dict[str, str] = {}
    selected: tuple[ProviderSpec, int] | None = None
    last_status: DataAvailability = "provider_unavailable"
    for position, provider in enumerate(providers):
        if skip_if is not None and skip_if(provider, accumulated):
            trace.append({"provider_id": provider.provider_id, "source_id": provider.source_id,
                          "chain_position": position, "status": "skipped", "reason": "preferred_field_available"})
            continue
        loader = loaders.get(provider.provider_id)
        if loader is None:
            trace.append(_trace(provider, position, "provider_unavailable", error_type="adapter_not_installed"))
            last_status = "provider_unavailable"
            continue
        try:
            facts = dict(_load_remaining_source(loader) if accumulated or bounded_loaders else loader() or {})
        except Exception as exc:  # provider boundaries must never leak raw transport errors
            last_status = classify_provider_exception(exc)
            trace.append(
                _trace(
                    provider,
                    position,
                    last_status,
                    error_type=safe_provider_error_type(exc),
                )
            )
            continue
        facts, provenance = _extract_field_provenance(facts)
        if not _has_usable_data(facts):
            last_status = "no_data"
            trace.append(_trace(provider, position, "no_data"))
            if facts.get("margin_coverage"):
                trace[-1]["margin_coverage"] = facts["margin_coverage"]
            if (facts.get("capital_flow_coverage") or {}).get("institutional_history"):
                trace[-1]["institutional_history_coverage"] = facts["capital_flow_coverage"]["institutional_history"]
            continue
        facts.setdefault("availability", "available")
        trace.append(_trace(provider, position, "available"))
        if (facts.get("capital_flow_coverage") or {}).get("institutional_history"):
            trace[-1]["institutional_history_coverage"] = facts["capital_flow_coverage"]["institutional_history"]
        if merge_preferred:
            if facts.get("observation_status") == "verified_empty":
                # A confirmed zero-event window is a usable observation, not a
                # missing collection to populate from conflicting lower data.
                if selected is None:
                    return ProviderExecution(facts=facts, provider=provider, chain_position=position,
                        trace=trace, availability="available",
                        field_sources={key: provider.provider_id for key in facts if key != "availability"})
                continue
            selected = selected or (provider, position)
            accumulated = _merge_preferred_fields(accumulated, facts, provider.provider_id, field_sources, provenance=provenance)
            # New preferred sources may supply only part of the existing
            # contract. Preserve the old first-usable fallback tail unchanged.
            if provider.source_id in {"tushare_proxy", "tushare"} or provider.provider_id in continue_after:
                continue
            break
        return ProviderExecution(
            facts=facts,
            provider=provider,
            chain_position=position,
            trace=trace,
            availability="available",
        )

    if selected is not None:
        return ProviderExecution(facts=accumulated, provider=selected[0], chain_position=selected[1],
                                 trace=trace, availability="available", field_sources=field_sources)
    return ProviderExecution(
        facts=failure_facts(last_status),
        provider=None,
        chain_position=None,
        trace=trace,
        availability=last_status,
    )


def _extract_field_provenance(facts, prefix=""):
    result, provenance = {}, {}
    for path, detail in (facts.get("_field_provenance") or {}).items():
        provenance[f"{prefix}.{path}" if prefix else path] = detail
    for key, value in facts.items():
        if key == "_field_provenance":
            continue
        if isinstance(value, dict):
            result[key], children = _extract_field_provenance(value, f"{prefix}.{key}" if prefix else key)
            provenance.update(children)
        else:
            result[key] = value
    return result, provenance


def _provenance_for_path(provenance, path):
    for key in sorted(provenance or {}, key=len, reverse=True):
        if path == key or path.startswith(key + "."):
            return provenance[key]
    return None


def _merge_preferred_fields(primary, secondary, provider_id, field_sources, prefix="", provenance=None):
    def empty(value):
        from research_system.market_data.native_field_contracts import native_empty_value
        return native_empty_value(value) or isinstance(value, float) and not math.isfinite(value)

    if not prefix and observation_conflicts(primary, secondary):
        return dict(primary)
    if not prefix:
        from .tushare_margin import select_margin_observation
        primary, secondary = select_margin_observation(primary, secondary)
        from .holder_count_history import select_holder_observation
        primary, secondary = select_holder_observation(primary, secondary)
        from .institutional_query_budget import select_institutional_observation
        primary, secondary = select_institutional_observation(primary, secondary)
        from .main_fund_flow import select_main_flow_observation
        primary, secondary = select_main_flow_observation(primary, secondary)
    result = dict(primary)
    for key, value in secondary.items():
        path = f"{prefix}.{key}" if prefix else key
        if isinstance(value, dict) and (isinstance(result.get(key), dict) or empty(result.get(key))):
            result[key] = _merge_preferred_fields(result.get(key) or {}, value, provider_id, field_sources, path, provenance)
        elif key == "adjust" and isinstance(value, str):
            if result.get(key) is None:
                result[key] = value
                detail = _provenance_for_path(provenance, path)
                field_sources[path] = {"provider": provider_id, **detail} if isinstance(detail, dict) else provider_id
        elif empty(result.get(key)) and not empty(value):
            result[key] = value
            if key not in {"availability", "message", "data_gap", "unavailable_interfaces"}:
                detail = _provenance_for_path(provenance, path)
                field_sources[path] = {"provider": provider_id, **detail} if isinstance(detail, dict) else provider_id
    return result


def observation_conflicts(primary, secondary):
    """Keep counts, dates and seat details from compatible event observations."""
    if primary.get("observation_status") == "verified_empty":
        return True
    if primary.get("observation_status") == "verified_non_empty":
        first = str(primary.get("latest_lhb_date") or "").replace("-", "")[:8]
        second = str(secondary.get("latest_lhb_date") or "").replace("-", "")[:8]
        return first != second
    return False


def _load_remaining_source(loader):
    from research_system.adapters.vendors.uzi_request_timeout import remaining_request_budget
    remaining = remaining_request_budget()
    if remaining is None:
        return loader() or {}
    # Use the existing collection deadline, preserving acquired values just
    # before the outer worker times out. No separate short fallback deadline.
    if remaining <= 0.1:
        raise TimeoutError("collection deadline reached")
    output = queue.Queue(maxsize=1)
    context = copy_context()
    def run():
        try:
            output.put((True, context.run(loader)))
        except Exception as exc:
            output.put((False, exc))
    threading.Thread(target=run, name="preferred-source-enrichment", daemon=True).start()
    try:
        ok, value = output.get(timeout=remaining - 0.1)
    except queue.Empty:
        raise TimeoutError("collection deadline reached") from None
    if not ok:
        raise value
    return value or {}


def classify_provider_exception(exc: Exception) -> DataAvailability:
    name = exc.__class__.__name__.lower()
    message = str(exc).lower()
    if any(token in message for token in ("no data", "empty result", "not found", "no lhb dates")):
        return "no_data"
    if any(token in message for token in ("429", "rate limit", "too many requests", "frequency limit")):
        return "rate_limited"
    if any(token in name for token in ("jsondecode", "parser", "decode")) or any(
        token in message for token in ("parse", "invalid json", "unexpected field", "schema")
    ):
        return "parse_failed"
    return "provider_unavailable"


def safe_provider_error_type(exc: Exception) -> str:
    """Return a stable, non-sensitive provider failure category.

    Some SDKs raise a plain ``Exception`` for an entitlement failure.  Keeping
    only the Python class made the data centre report that case as an opaque
    source outage.  The categories below deliberately disclose no response
    body, token or request URL; they only preserve the operational distinction
    needed to decide whether retrying can help.
    """

    message = str(exc).lower()
    if any(
        token in message
        for token in (
            "没有接口",
            "无权限",
            "permission denied",
            "not authorized",
            "unauthorized",
            "forbidden",
        )
    ):
        return "PermissionDenied"
    if any(token in message for token in ("429", "rate limit", "too many requests")):
        return "RateLimited"
    return exc.__class__.__name__


def failure_facts(status: DataAvailability) -> dict[str, Any]:
    messages = {
        "no_data": "数据源在当前查询范围内没有记录",
        "provider_unavailable": "数据源暂时不可用，请稍后重试",
        "rate_limited": "数据源请求频率受限，请稍后重试",
        "parse_failed": "数据源返回格式暂时无法解析",
        "available": "数据可用",
    }
    return {
        "availability": status,
        "data_gap": [status] if status != "available" else [],
        "message": messages[status],
    }


def _has_usable_data(facts: dict[str, Any]) -> bool:
    status = str(facts.get("availability") or "").strip().lower()
    if status in {"no_data", "provider_unavailable", "rate_limited", "parse_failed", "data_gap", "degraded"}:
        return False
    return any(
        value not in (None, "", [], {})
        for key, value in facts.items()
        if key not in {"availability", "message", "note", "data_gap"}
    )


def _trace(
    provider: ProviderSpec,
    position: int,
    status: DataAvailability,
    *,
    error_type: str | None = None,
) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "provider_id": provider.provider_id,
        "source_id": provider.source_id,
        "chain_position": position,
        "status": status,
    }
    if error_type:
        payload["error_type"] = error_type
    return payload
