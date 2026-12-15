from __future__ import annotations

import logging
import math
import queue
import threading
from collections.abc import Callable, Mapping, MutableMapping
from contextvars import copy_context
from dataclasses import dataclass, field
from itertools import count
from typing import Any, Literal, NotRequired, TypedDict, TypeVar

from research_system.adapters.vendors.provider_registry import ProviderSpec
from research_system.contracts.providers import (
    DataAvailability,
    Provider,
    ProviderError,
    ProviderReason,
    ProviderRequest,
    ProviderResult,
)

_LOGGER = logging.getLogger(__name__)
_FAILURES = count(1)
T = TypeVar("T")

# HTTP libraries use OSError for transport failures. The rest cover
# unsupported SDK operations, missing dependencies and tabular payload parsing.
RESPONSE_ERRORS = (
    OSError, RuntimeError, ImportError, AttributeError, LookupError, TypeError, ValueError, OverflowError,
)


class ProviderTrace(TypedDict):
    provider_id: str
    source_id: str
    chain_position: int
    status: DataAvailability | Literal["skipped"]
    reason: NotRequired[Literal["preferred_field_available"]]
    error_type: NotRequired[str]
    margin_coverage: NotRequired[object]
    institutional_history_coverage: NotRequired[object]


class SourceFailure(ProviderError):
    """Retain the public trace category independently of the retry decision."""

    def __init__(self, reason_code: ProviderReason, retryable: bool, error_type: str) -> None:
        super().__init__(reason_code, retryable)
        self.error_type = error_type

    @classmethod
    def from_exception(cls, exc: Exception, error_type: str) -> SourceFailure:
        reason = classify_provider_exception(exc)
        retryable = reason in {"rate_limited", "provider_unavailable"} and safe_provider_error_type(exc) != "PermissionDenied"
        return cls(reason, retryable, error_type)


def record_source_failure(operation: str, exc: Exception) -> None:
    failure = exc if isinstance(exc, ProviderError) else SourceFailure.from_exception(exc, type(exc).__name__)
    category = failure.error_type if isinstance(failure, SourceFailure) else type(exc).__name__
    _LOGGER.warning(
        "provider.%s failed reason=%s type=%s retryable=%s",
        operation, failure.reason_code, category, failure.retryable,
    )


def query_provider(operation: str, loader: Callable[[], T]) -> T:
    """Isolate optional SDK errors without propagating credentials in their context."""
    try:
        result = loader()
    except ProviderError:
        raise
    except Exception as exc:  # noqa: BLE001 - third-party SDKs also raise plain Exception for permission errors
        _LOGGER.error("provider.%s failed type=%s count=%d", operation, type(exc).__name__, next(_FAILURES))
        failure = SourceFailure.from_exception(exc, safe_provider_error_type(exc))
    else:
        return result
    raise failure


@dataclass(frozen=True, slots=True)
class RegisteredProvider:
    loaders: Mapping[str, Callable[[], Mapping[str, Any] | None]]
    bounded: bool

    def fetch(self, req: ProviderRequest) -> ProviderResult:
        loader = self.loaders.get(req.provider_id)
        if loader is None:
            raise SourceFailure("provider_unavailable", False, "adapter_not_installed")

        def load_facts() -> Mapping[str, Any]:
            raw = load_remaining_source(loader) if self.bounded else parse_provider_facts(loader())
            return dict(raw)

        return ProviderResult(req, query_provider("fetch", load_facts))


@dataclass(frozen=True)
class ProviderExecution:
    facts: dict[str, Any]
    provider: ProviderSpec | None
    chain_position: int | None
    trace: list[ProviderTrace]
    availability: DataAvailability
    field_sources: dict[str, Any] = field(default_factory=dict)

    @property
    def contributing_provider_ids(self) -> set[str]:
        return {
            str(value.get("provider") or value.get("provider_id")) if isinstance(value, dict) else str(value)
            for value in self.field_sources.values()
        }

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
    """Use the first usable source unless the configured chain calls for field enrichment."""
    merge = merge_preferred and (
        bool(continue_after) or any(p.source_id in {"tushare_proxy", "tushare"} for p in providers)
    )
    chain = ProviderChain()
    for position, provider in enumerate(providers):
        if skip_if is not None and skip_if(provider, chain.accumulated):
            chain.trace.append(
                {
                    "provider_id": provider.provider_id,
                    "source_id": provider.source_id,
                    "chain_position": position,
                    "status": "skipped",
                    "reason": "preferred_field_available",
                }
            )
            continue
        request = ProviderRequest(provider.provider_id, provider.source_id, position)
        adapter = RegisteredProvider(loaders, bool(chain.accumulated) or bounded_loaders)
        result = chain.fetch_source(adapter, request)
        if result is None:
            continue
        facts, provenance = _parse_field_provenance(result.facts)
        if not chain.record_availability(request, facts):
            continue
        if not merge:
            return ProviderExecution(facts, provider, position, chain.trace, "available")
        if facts.get("observation_status") == "verified_empty":
            # A confirmed zero-event window cannot be filled from conflicting lower sources.
            if chain.selected is None:
                return ProviderExecution(
                    facts,
                    provider,
                    position,
                    chain.trace,
                    "available",
                    {key: provider.provider_id for key in facts if key != "availability"},
                )
            continue
        chain.selected = chain.selected or (provider, position)
        chain.accumulated = merge_preferred_fields(
            chain.accumulated, facts, provider.provider_id, chain.field_sources, provenance=provenance
        )
        if (
            provider.source_id not in {"tushare_proxy", "tushare"}
            and provider.provider_id not in continue_after
        ):
            break
    return chain.finish()


@dataclass(slots=True)
class ProviderChain:
    trace: list[ProviderTrace] = field(init=False, default_factory=list)
    accumulated: dict[str, Any] = field(init=False, default_factory=dict)
    field_sources: dict[str, str | Mapping[str, Any]] = field(init=False, default_factory=dict)
    selected: tuple[ProviderSpec, int] | None = field(init=False, default=None)
    last_status: DataAvailability = field(init=False, default="provider_unavailable")

    def fetch_source(self, provider: Provider, request: ProviderRequest) -> ProviderResult | None:
        try:
            result = provider.fetch(request)
        except ProviderError as exc:
            self.last_status = exc.reason_code
            kind = exc.error_type if isinstance(exc, SourceFailure) else type(exc).__name__
            self.trace.append(_trace(request, exc.reason_code, error_type=kind))
        else:
            return result
        return None

    def record_availability(self, request: ProviderRequest, facts: MutableMapping[str, Any]) -> bool:
        usable = _parse_availability(facts)
        if usable:
            facts.setdefault("availability", "available")
            row = _trace(request, "available")
        else:
            self.last_status = "no_data"
            row = _trace(request, "no_data")
            if facts.get("margin_coverage"):
                row["margin_coverage"] = facts["margin_coverage"]
        coverage = facts.get("capital_flow_coverage")
        if coverage and coverage.get("institutional_history"):
            row["institutional_history_coverage"] = coverage["institutional_history"]
        self.trace.append(row)
        return usable

    def finish(self) -> ProviderExecution:
        if self.selected is None:
            return ProviderExecution(failure_facts(self.last_status), None, None, self.trace, self.last_status)
        provider, position = self.selected
        return ProviderExecution(
            self.accumulated, provider, position, self.trace, "available", self.field_sources
        )


def _parse_field_provenance(
    facts: Mapping[str, Any], prefix: str = ""
) -> tuple[dict[str, Any], Mapping[str, Any]]:
    result: dict[str, object] = {}
    provenance: dict[str, object] = {}
    for path, detail in (facts.get("_field_provenance") or {}).items():
        provenance[f"{prefix}.{path}" if prefix else path] = detail
    for key, value in facts.items():
        if key == "_field_provenance":
            continue
        if isinstance(value, dict):
            result[key], children = _parse_field_provenance(value, f"{prefix}.{key}" if prefix else key)
            provenance.update(children)
        else:
            result[key] = value
    return result, provenance


def find_field_provenance(provenance: Mapping[str, Any] | None, path: str) -> object:
    if provenance is None:
        return None
    for key in sorted(provenance, key=len, reverse=True):
        if path == key or path.startswith(key + "."):
            return provenance[key]
    return None


ObservationPair = tuple[Mapping[str, Any], Mapping[str, Any]]
ObservationSelector = Callable[[Mapping[str, Any], Mapping[str, Any]], ObservationPair]


def _select_observations(primary: Mapping[str, Any], secondary: Mapping[str, Any]) -> ObservationPair:
    from research_system.adapters.tushare.margin import select_margin_observation

    from .holder_count_history import select_holder_observation
    from .institutional_query_budget import select_institutional_observation
    from .main_fund_flow import select_main_flow_observation

    selectors: tuple[ObservationSelector, ...] = (
        select_margin_observation,
        select_holder_observation,
        select_institutional_observation,
        select_main_flow_observation,
    )
    for select in selectors:
        primary, secondary = select(primary, secondary)
    return primary, secondary


def _empty_field(value: object) -> bool:
    from research_system.contracts.native_fields import native_empty_value

    return native_empty_value(value) or isinstance(value, float) and not math.isfinite(value)


def _prefer_secondary(key: str, current: object, incoming: object) -> bool:
    if key == "adjust" and isinstance(incoming, str):
        return current is None
    return _empty_field(current) and not _empty_field(incoming)


def merge_preferred_fields(
    primary: Mapping[str, Any],
    secondary: Mapping[str, Any],
    provider_id: str,
    field_sources: MutableMapping[str, str | Mapping[str, Any]],
    prefix: str = "",
    provenance: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    if not prefix:
        if observation_conflicts(primary, secondary):
            return dict(primary)
        primary, secondary = _select_observations(primary, secondary)
    result = dict(primary)
    for key, value in secondary.items():
        path = f"{prefix}.{key}" if prefix else key
        current = result.get(key)
        if isinstance(value, dict) and (isinstance(current, dict) or _empty_field(current)):
            result[key] = merge_preferred_fields(
                parse_provider_facts(current), value, provider_id, field_sources, path, provenance
            )
        elif _prefer_secondary(key, current, value):
            result[key] = value
            if key not in {"availability", "message", "data_gap", "unavailable_interfaces"}:
                detail = find_field_provenance(provenance, path)
                field_sources[path] = (
                    {"provider": provider_id, **detail} if isinstance(detail, dict) else provider_id
                )
    return result


def _parse_lhb_date(facts: Mapping[str, Any]) -> str:
    return str(facts.get("latest_lhb_date") or "").replace("-", "")[:8]


def observation_conflicts(primary: Mapping[str, Any], secondary: Mapping[str, Any]) -> bool:
    """Keep counts, dates and seat details from compatible event observations."""
    if primary.get("observation_status") == "verified_empty":
        return True
    if primary.get("observation_status") == "verified_non_empty":
        return _parse_lhb_date(primary) != _parse_lhb_date(secondary)
    return False


def parse_provider_facts(raw: Mapping[str, Any] | None) -> Mapping[str, Any]:
    # SDKs report an empty query as either None or an empty mapping.
    return raw or {}


def load_remaining_source(loader: Callable[[], Mapping[str, Any] | None]) -> Mapping[str, Any]:
    from research_system.adapters.vendors.uzi_request_timeout import (
        remaining_request_budget,
    )

    remaining = remaining_request_budget()
    if remaining is None:
        return parse_provider_facts(loader())
    # Use the existing collection deadline, preserving acquired values just
    # before the outer worker times out. No separate short fallback deadline.
    if remaining <= 0.1:
        raise TimeoutError("collection deadline reached")
    output: queue.Queue[tuple[Literal[True], Mapping[str, Any] | None] | tuple[Literal[False], Exception]] = (
        queue.Queue(maxsize=1)
    )
    context = copy_context()

    def run() -> None:
        try:
            output.put((True, context.run(loader)))
        except Exception as exc:  # noqa: BLE001 - deliver third-party worker failures across the deadline queue
            _LOGGER.error("provider.worker failed type=%s count=%d", type(exc).__name__, next(_FAILURES))
            output.put((False, exc))

    threading.Thread(target=run, name="preferred-source-enrichment", daemon=True).start()
    try:
        outcome = output.get(timeout=remaining - 0.1)
    except queue.Empty:
        raise TimeoutError("collection deadline reached") from None
    if not outcome[0]:
        raise outcome[1]
    return parse_provider_facts(outcome[1])


def classify_provider_exception(exc: Exception) -> ProviderReason:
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


def _parse_availability(facts: Mapping[str, Any]) -> bool:
    status = str(facts.get("availability") or "").strip().lower()
    if status in {"no_data", "provider_unavailable", "rate_limited", "parse_failed", "data_gap", "degraded"}:
        return False
    return any(
        value not in (None, "", [], {})
        for key, value in facts.items()
        if key not in {"availability", "message", "note", "data_gap"}
    )


def _trace(
    request: ProviderRequest,
    status: DataAvailability,
    *,
    error_type: str | None = None,
) -> ProviderTrace:
    payload: ProviderTrace = {
        "provider_id": request.provider_id,
        "source_id": request.source_id,
        "chain_position": request.chain_position,
        "status": status,
    }
    if error_type:
        payload["error_type"] = error_type
    return payload
