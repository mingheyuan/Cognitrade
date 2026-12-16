"""Shared LLM request policy for the UZI research stages."""

from __future__ import annotations

import inspect
import logging
import re
import socket
import ssl
from collections.abc import Callable, Iterable, Mapping, Sequence
from contextvars import ContextVar, copy_context
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from functools import wraps
from math import isfinite
from pathlib import Path
from random import random
from threading import Condition, Event, Lock
from time import monotonic, sleep
from typing import Any, NamedTuple, NotRequired, TypedDict, cast
from uuid import uuid4

import httpx
from pydantic import ValidationError
from pydantic_core import ErrorDetails

from research_system.configuration.settings import Settings
from research_system.runtime.event_store import record_runtime_failure
from research_system.runtime.providers.codex_provider import CodexProvider
from research_system.runtime.providers.errors import (
    LLMCancelledError,
    LLMDeadlineError,
    LLMProviderError,
    StructuredOutputError,
)

DEFAULT_UZI_LLM_REQUEST_TIMEOUT_SECONDS = 480.0
DEFAULT_UZI_LLM_PROFILE_REQUEST_TIMEOUT_SECONDS = {
    "lite": 240.0,
    "medium": 600.0,
    "deep": 900.0,
}
DEFAULT_UZI_LLM_BUY_ZONE_REQUEST_TIMEOUT_SECONDS = 300.0
DEFAULT_UZI_LLM_MAX_CONCURRENCY = 2
DEFAULT_UZI_LLM_TRANSIENT_RETRIES = 2
DEFAULT_UZI_LLM_RETRY_BASE_SECONDS = 2.0
DEFAULT_UZI_LLM_RETRY_MAX_SECONDS = 60.0
_SEMAPHORE_LOCK = Lock()
_SEMAPHORES: dict[int, _RequestLimiter] = {}
_LOGGER = logging.getLogger("uvicorn.error")
# Worker-local dispatch/entry times; never mutate a provider shared by stocks.
_STAGE_DISPATCH: ContextVar[tuple[float, float] | None] = ContextVar("uzi_stage_dispatch", default=None)


class UziRequestCancelled(RuntimeError):
    """The caller cancelled a queued or active model stage."""


class UziRequestDeadline(TimeoutError):
    """A model stage exhausted its queue/request/recovery budget."""


_QUALITATIVE_GROUP_VALIDATION_FIELDS = {
    "qualitative_dimension_membership_mismatch": frozenset({"dimensions"}),
    "qualitative_repeated_finding": frozenset({"dimensions.0.evidence", "dimensions.1.evidence"}),
    "qualitative_ungrounded_url": frozenset({"dimensions.0.evidence", "dimensions.1.evidence"}),
}


_FACTUAL_EVIDENCE_FIELDS = ("url", "retrieved_at", "finding")


def _safe_factual_missing_fields(value: object) -> tuple[str, ...]:
    if (
        type(value) is not tuple or not 1 <= len(value) <= len(_FACTUAL_EVIDENCE_FIELDS)
        or any(type(field) is not str or field not in _FACTUAL_EVIDENCE_FIELDS for field in value)
        or len(set(value)) != len(value)
    ):
        return ()
    return tuple(field for field in _FACTUAL_EVIDENCE_FIELDS if field in value)


class UziFactualEvidenceValidationError(ValueError):
    """The existing factual rejection, with finite field names and no values."""

    def __init__(self, *, missing_fields: tuple[str, ...]) -> None:
        fields = _safe_factual_missing_fields(missing_fields)
        if not fields:
            raise ValueError("invalid factual evidence validation diagnostic")
        self.missing_fields = fields
        # Keep Pydantic's value_error type and the established parent reason.
        super().__init__("factual evidence requires URL and a concrete finding")


class UziQualitativeValidationError(ValueError):
    """A post-parse group rejection carrying a fixed field/reason pair plus optional diagnostic detail."""

    def __init__(self, *, field: str, code: str, detail: str | None = None) -> None:
        if (
            type(field) is not str or type(code) is not str
            or field not in _QUALITATIVE_GROUP_VALIDATION_FIELDS.get(code, ())
        ):
            raise ValueError("invalid qualitative validation diagnostic")
        self.field = field
        self.code = code
        self.detail = str(detail)[:600] if detail else None
        super().__init__(code)


EXHAUSTED_MODEL_FAILURES = frozenset({
    "llm_cancelled", "llm_stage_deadline", "llm_queue_timeout",
    "llm_transport_timeout", "llm_provider_unavailable",
})


class UziStageFailures(RuntimeError):
    """A request-local vector; never flatten unrelated concurrent causes."""

    def __init__(self, failures: Sequence[Mapping[str, object]]) -> None:
        self.failures = [dict(row) for row in failures]
        super().__init__("; ".join(f"{row.get('stage')}: {row.get('kind')}" for row in self.failures))


def collect_exception_chain(exc: Exception) -> list[Exception]:
    chain: list[Exception] = []
    seen: set[int] = set()
    current: BaseException | None = exc
    while isinstance(current, Exception) and id(current) not in seen:
        chain.append(current)
        seen.add(id(current))
        current = current.__cause__ or current.__context__
    return chain


_NON_TRANSIENT_PROVIDER_CODES = frozenset(
    {
        "insufficient_quota",
        "credit_balance_exhausted",
        "billing_hard_limit_reached",
        "organization_spend_limit_exceeded",
        "project_spend_limit_exceeded",
        "organization_usage_limit_exceeded",
        "invalid_api_key",
        "permission_denied",
    }
)


def _diagnostic_token(value: object) -> str | None:
    """Only bounded identifiers, never response messages or arbitrary headers."""
    if isinstance(value, str) and re.fullmatch(r"[A-Za-z0-9_.:/-]{1,512}", value):
        return value
    return None


def _retry_after_seconds(value: object) -> float | None:
    if not isinstance(value, (str, int, float)):
        return None
    seconds: float | None
    try:
        seconds = float(value)
    except (TypeError, ValueError):
        # Retry-After accepts an HTTP date as well as a numerical delay.
        try:
            date = parsedate_to_datetime(str(value))
            seconds = (date - datetime.now(timezone.utc)).total_seconds()
        except (TypeError, ValueError, OverflowError):
            # A malformed or timezone-less header provides no usable delay.
            seconds = None
    return max(seconds, 0.0) if seconds is not None and isfinite(seconds) else None


class _ProviderMetadata(TypedDict, total=False):
    provider_status_code: int
    provider_error_chain: list[str]
    provider_error_code: str
    provider_error_type: str
    provider_request_id: str
    retry_after_seconds: float


# Fixed type identities only: str(exc), request URLs, certificate details
# and response bodies can contain credentials or user input. In particular
# a connection error has no HTTP status to invent. Old text-only records
# cannot establish an underlying transport cause retroactively.
_TRANSPORT_CAUSES: dict[type[BaseException], str] = {
    **{
        kind: f"httpx.{kind.__name__}"
        for kind in (
            httpx.ConnectError,
            httpx.ReadError,
            httpx.WriteError,
            httpx.CloseError,
            httpx.ConnectTimeout,
            httpx.ReadTimeout,
            httpx.WriteTimeout,
            httpx.PoolTimeout,
            httpx.RemoteProtocolError,
            httpx.LocalProtocolError,
            httpx.ProxyError,
        )
    },
    ssl.SSLCertVerificationError: "ssl.SSLCertVerificationError",
    ssl.SSLError: "ssl.SSLError",
    socket.gaierror: "socket.gaierror",
    ConnectionResetError: "builtins.ConnectionResetError",
    ConnectionRefusedError: "builtins.ConnectionRefusedError",
    BrokenPipeError: "builtins.BrokenPipeError",
}


def _read_provider_error(error: Exception, metadata: _ProviderMetadata) -> None:
    # External SDK exceptions expose different subsets of response metadata.
    status = getattr(error, "status_code", None)
    if isinstance(status, int) and not isinstance(status, bool) and 100 <= status <= 599:
        metadata["provider_status_code"] = status
    body = getattr(error, "body", None)
    body = body.get("error", body) if isinstance(body, dict) else {}
    for field in ("code", "type"):
        value = body.get(field) if isinstance(body, dict) else None
        token = _diagnostic_token(value or getattr(error, field, None))
        if token:
            if field == "code":
                metadata["provider_error_code"] = token
            else:
                metadata["provider_error_type"] = token
    headers = getattr(getattr(error, "response", None), "headers", {})
    if not hasattr(headers, "get"):
        headers = {}
    request_id = _diagnostic_token(getattr(error, "request_id", None) or headers.get("x-request-id"))
    if request_id:
        metadata["provider_request_id"] = request_id
    delay = _retry_after_seconds(headers.get("retry-after") or headers.get("Retry-After"))
    if delay is not None:
        metadata["retry_after_seconds"] = delay


def _provider_error_metadata(exc: Exception) -> _ProviderMetadata:
    """Read the SDK cause retained by both provider parse paths.

    Old persisted errors only have text. Recognize their status/code without
    inventing response headers or a provider request ID that was never saved.
    """
    metadata: _ProviderMetadata = {}
    chain = collect_exception_chain(exc)
    causes = [_TRANSPORT_CAUSES[type(error)] for error in chain[:8] if type(error) in _TRANSPORT_CAUSES]
    if causes:
        metadata["provider_error_chain"] = causes
    for error in chain:
        _read_provider_error(error, metadata)
    detail = str(exc)
    if "provider_status_code" not in metadata:
        match = re.search(r"Error code:\s*([45]\d\d)\b", detail, flags=re.IGNORECASE)
        if match:
            metadata["provider_status_code"] = int(match[1])
    if "provider_status_code" in metadata:
        for field in ("code", "type"):
            match = re.search(rf"['\"]{field}['\"]\s*:\s*['\"]([a-zA-Z0-9_-]+)['\"]", detail)
            token = _diagnostic_token(match[1]) if match else None
            if token:
                if field == "code":
                    metadata.setdefault("provider_error_code", token)
                else:
                    metadata.setdefault("provider_error_type", token)
    return metadata


def _status_retryable(metadata: _ProviderMetadata) -> bool | None:
    code = metadata.get("provider_error_code")
    if code is not None:
        code = str(code).lower()
    error_type = metadata.get("provider_error_type")
    if error_type is not None:
        error_type = str(error_type).lower()
    status = metadata.get("provider_status_code")
    if code in _NON_TRANSIENT_PROVIDER_CODES or error_type == "insufficient_quota":
        return False
    if code in {
        "httpconnectionfailed",
        "responsestreamconnectionfailed",
        "responsestreamdisconnected",
        "serveroverloaded",
        "internalservererror",
    }:
        return True  # Codex protocol error, without inventing an HTTP status.
    if status == 429:
        return not code or error_type == "rate_limit_error" or code in {
            "gateway_concurrency_limit", "rate_limit_exceeded", "slow_down",
        }
    if status is not None:
        return status in {500, 502, 503, 504}
    return None


def model_failure_kind(exc: Exception) -> str:
    from domain_packs.finance_ashare.subagents.uzi_input_views import (
        UziInputBudgetExceeded,
    )

    if isinstance(exc, UziStageFailures):
        kinds = {str(row.get("kind")) for row in exc.failures}
        return next((kind for kind in (
            "llm_cancelled", "llm_stage_deadline", "llm_queue_timeout",
            "llm_transport_timeout", "llm_provider_unavailable", "pipeline_failure", "agent_content_invalid", "source_gap",
        ) if kind in kinds), "agent_content_invalid")
    chain = collect_exception_chain(exc)
    if any(isinstance(error, (LLMCancelledError, UziRequestCancelled)) for error in chain):
        return "llm_cancelled"
    if any(isinstance(error, (LLMDeadlineError, UziRequestDeadline)) for error in chain):
        return "llm_queue_timeout" if "queue_timeout" in str(exc) else "llm_stage_deadline"
    if any(isinstance(error, (ValidationError, StructuredOutputError, UziQualitativeValidationError)) for error in chain):
        return "agent_content_invalid"
    if any(isinstance(error, UziInputBudgetExceeded) for error in chain):
        return "pipeline_failure"
    # Compatibility with older persisted per-group errors. Inspect the error
    # type before its message: invalid model text may itself mention timeout
    # or bad gateway without describing a transport failure.
    detail = f"{exc.__class__.__name__}:{exc}".lower()
    if "validationerror:" in detail or "structuredoutputerror:" in detail:
        return "agent_content_invalid"
    if "input_budget_exceeded" in detail:
        return "pipeline_failure"
    if _provider_error_metadata(exc).get("provider_status_code"):
        # Provider rejection (including auth/quota) must not trigger content
        # repair. Its retryability is a separate, structured decision.
        return "llm_provider_unavailable"
    if any(marker in detail for marker in (
        "no_grounded_citation_after_analysis", "grounded_citations_below_two_after_analysis",
        "frozen_citations_unavailable", "requires_two_cited_sources",
    )):
        return "source_gap"
    if "cancelled" in detail or "canceled" in detail:
        return "llm_cancelled"
    if "queue_timeout" in detail:
        return "llm_queue_timeout"
    if "deadline" in detail:
        return "llm_stage_deadline"
    if "timeout" in detail or "timed out" in detail:
        return "llm_transport_timeout"
    if any(marker in detail for marker in (
        "llm_request_failed", "provider_unavailable", "upstream_error",
        "connectionerror", "connection error", "connection aborted", "connection reset",
        "remote end closed", "remote disconnected", "server disconnected",
        "unexpected_eof", "eof occurred", "ssl: unexpected_eof",
        "service unavailable", "bad gateway",
        "error code: 502", "error code: 503", "error code: 504",
    )):
        return "llm_provider_unavailable"
    return "agent_content_invalid"


_VALIDATION_REASON_ALLOWLIST = {
    **{("value_error", f"Value error, {code}"): code for code in (
        "qualitative_archive_binding_unknown", "qualitative_archive_binding_conflict",
        "qualitative_archive_binding_ambiguous", "qualitative_archive_binding_date_missing",
    )},
    ("value_error", "Value error, override_reason is required when overriding the rule engine"):
        "roleplay_override_reason_missing",
    ("value_error", "Value error, active signal requires a finite score in [0, 100]"):
        "roleplay_active_score_missing",
    ("value_error", ("Value error, vote rationale must cite a concrete number, observed fact, explicit "
                     "data gap, or an explicit abstention for skip/insufficient_evidence")):
        "roleplay_rationale_grounding_missing",
    ("value_error", "Value error, evidence URL must be HTTP(S)"):
        "qualitative_evidence_url_invalid",
    ("value_error", "Value error, unknown evidence must explicitly explain the missing fact"):
        "qualitative_unknown_gap_not_disclosed",
    ("value_error", "Value error, factual evidence requires URL, retrieval date and a concrete finding"):
        "qualitative_factual_evidence_incomplete",
    ("value_error", "Value error, factual evidence requires URL and a concrete finding"):
        "qualitative_factual_evidence_incomplete",
}


class _ValidationReason(TypedDict):
    field: str
    code: str
    missing_fields: NotRequired[list[str]]


def _safe_validation_reasons(errors: list[ErrorDetails]) -> dict[tuple[str, str], _ValidationReason]:
    """Translate only exact fixed validator messages; never echo arbitrary text.

    Prefix/substring matching would mislabel messages containing model output,
    provider details or secrets. Unknown errors keep only legacy field/type.
    """
    reasons: dict[tuple[str, str], _ValidationReason] = {}
    for error in errors:
        code = _VALIDATION_REASON_ALLOWLIST.get((error["type"], error["msg"]))
        if not code:
            continue
        field = ".".join(str(value) for value in error["loc"])
        reason = reasons.setdefault((field, code), {"field": field, "code": code})
        context = error.get("ctx")
        cause = context.get("error") if context is not None else None
        # Pydantic retains our ValueError in ctx.error. Do not persist ctx or
        # infer details from arbitrary messages/duck-typed attributes. Recheck
        # the finite tuple before serialization in case attributes mutated.
        if (
            code == "qualitative_factual_evidence_incomplete"
            and type(cause) is UziFactualEvidenceValidationError
            and (fields := _safe_factual_missing_fields(cause.missing_fields))
        ):
            reason["missing_fields"] = list(fields)
    return reasons


def _validation_diagnostics(chain: list[Exception]) -> dict[str, object]:
    validation = next((error for error in chain if isinstance(error, ValidationError)), None)
    fields: set[str] = set()
    codes: set[str] = set()
    reasons: dict[tuple[str, str], _ValidationReason] = {}
    if validation is not None:
        errors = validation.errors(include_input=False, include_context=True, include_url=False)
        fields = {".".join(str(v) for v in error["loc"]) for error in errors}
        codes = {str(error["type"]) for error in errors}
        reasons = _safe_validation_reasons(errors)
    # Only live typed rejections establish these causes. Do not infer them
    # from old ValueError strings or duck-typed exception attributes. Recheck
    # the finite pair allowlist here so mutated attributes cannot leak text.
    group_reasons = {
        (error.field, error.code)
        for error in chain
        if isinstance(error, UziQualitativeValidationError)
        and type(error.field) is str and type(error.code) is str
        and error.field in _QUALITATIVE_GROUP_VALIDATION_FIELDS.get(error.code, ())
    }
    if validation is None and not group_reasons:
        return {}
    for field, code in group_reasons:
        fields.add(field)
        codes.add("value_error")
        reasons.setdefault((field, code), {"field": field, "code": code})
    diagnostics: dict[str, object] = {
        "validation_fields": sorted(fields), "validation_codes": sorted(codes)
    }
    if reasons:
        diagnostics["validation_reasons"] = [reasons[key] for key in sorted(reasons)]
    return diagnostics


def model_failure_record(exc: Exception, *, stage: str) -> dict[str, object]:
    """Persist type, field paths and allowlisted reasons, never raw input/text."""
    chain = collect_exception_chain(exc)
    record: dict[str, object] = {
        "stage": stage, "kind": model_failure_kind(exc), "error_type": type(exc).__name__,
    }
    provider_metadata: _ProviderMetadata = _provider_error_metadata(exc) if record["kind"] not in {"agent_content_invalid", "pipeline_failure"} else {}
    if provider_metadata:
        # A deadline/cancellation during Retry-After still has a real provider
        # cause. Keep its trace, without changing the terminal failure kind.
        record.update(provider_metadata)
        retryable = _status_retryable(provider_metadata)
        record["provider_retryable"] = (
            retryable if retryable is not None else _is_transient_upstream_failure(exc)
        )
    elif record["kind"] == "llm_provider_unavailable":
        record["provider_retryable"] = _is_transient_upstream_failure(exc)
    record.update(_validation_diagnostics(chain))
    return record


def execution_failure_records(execution: Mapping[str, object], *, stage: str) -> list[dict[str, object]]:
    records = execution.get("failure_records")
    if isinstance(records, list) and records:
        return [dict(row) for row in records if isinstance(row, dict)]
    # Older executions stored one error or a list of text errors without a failure vector.
    previous = execution.get("errors")
    items = [execution.get("error")]
    if previous:
        items.extend(cast(Iterable[object], previous))
    errors = [str(error) for error in items if error]
    causes = [error for error in errors if not error.startswith((
        "missing_dimensions:", "missing_investor_ids:", "cross_domain_associations_below_three:",
    ))]
    return [model_failure_record(RuntimeError(error), stage=stage) for error in causes or errors]


def check_uzi_request_control(cancellation: Event | None, deadline_at: float | None) -> None:
    if cancellation is not None and cancellation.is_set():
        raise UziRequestCancelled("uzi_request_cancelled")
    if deadline_at is not None and monotonic() >= deadline_at:
        raise UziRequestDeadline("uzi_stage_deadline_exceeded")


class _RequestLimiter:
    """Work-conserving per-report admission; FIFO for equally served owners.

    A holding may borrow every idle slot, but its fan-out cannot stay ahead of
    other waiting holdings with fewer active requests. Legacy calls all share
    the None owner and retain their existing FIFO behavior.
    """

    def __init__(self, limit: int) -> None:
        self.limit = limit
        self.active = 0
        self.active_by_owner: dict[object | None, int] = {}
        self.last_admitted: dict[object | None, int] = {}
        self.admission_sequence = 0
        self.waiters: list[tuple[object, object | None]] = []
        self.condition = Condition()

    def acquire(self, cancellation: Event | None, deadline_at: float, *, owner: object | None = None) -> None:
        ticket = (object(), owner)
        with self.condition:
            self.waiters.append(ticket)
            try:
                while True:
                    check_uzi_request_control(cancellation, deadline_at)
                    next_ticket = min(self.waiters, key=lambda item: (
                        self.active_by_owner.get(item[1], 0), self.last_admitted.get(item[1], -1),
                    ))
                    if next_ticket is ticket and self.active < self.limit:
                        self.active += 1
                        self.active_by_owner[owner] = self.active_by_owner.get(owner, 0) + 1
                        self.admission_sequence += 1
                        self.last_admitted[owner] = self.admission_sequence
                        return
                    self.condition.wait(timeout=min(0.25, max(deadline_at - monotonic(), 0)))
            finally:
                self.waiters.remove(ticket)
                self._forget_idle_owner(owner)
                self.condition.notify_all()

    def release(self, *, owner: object | None = None) -> None:
        with self.condition:
            self.active -= 1
            remaining = self.active_by_owner[owner] - 1
            if remaining:
                self.active_by_owner[owner] = remaining
            else:
                del self.active_by_owner[owner]
            self._forget_idle_owner(owner)
            self.condition.notify_all()

    def _forget_idle_owner(self, owner: object | None) -> None:
        if owner not in self.active_by_owner and not any(item[1] is owner for item in self.waiters):
            self.last_admitted.pop(owner, None)


class _ControlledProvider:
    def __init__(self, provider: Any, cancellation: Event | None, deadline_at: float | None, callback: Any) -> None:
        self._provider = provider
        self._uzi_cancellation = cancellation or provider_cancellation(provider)
        self._uzi_deadline_at = _earliest_deadline(deadline_at, provider_deadline(provider))
        self._uzi_progress_callback = callback or _provider_progress(provider)
        self._uzi_request_owner: object = provider._uzi_request_owner if isinstance(provider, _ControlledProvider) else object()

    def __getattr__(self, name: str) -> Any:
        return getattr(self._provider, name)


def provider_settings(provider: object) -> object:
    if isinstance(provider, CodexProvider):
        return provider.settings
    # The request control proxy forwards optional settings from an injected provider.
    return getattr(provider, "settings", None)


def provider_available(provider: object) -> bool:
    if isinstance(provider, CodexProvider):
        return provider.available
    # A parse-only provider has no explicit availability flag.
    return provider is not None and bool(getattr(provider, "available", True))



def provider_reads_frozen(provider: object) -> bool:
    # Standalone providers may implement structured parsing without a document reader.
    value = provider.supports_frozen_reading if isinstance(provider, CodexProvider) else getattr(
        provider, "supports_frozen_reading", False
    )
    return value is True


def provider_metadata(provider: object) -> object:
    # Transport metadata is optional and may be populated after each response.
    return provider.last_call_metadata if isinstance(provider, CodexProvider) else getattr(
        provider, "last_call_metadata", {}
    )


def provider_cancellation(provider: object) -> Event | None:
    # Direct calls can bind request controls dynamically, even on a built-in provider.
    return provider._uzi_cancellation if isinstance(provider, _ControlledProvider) else getattr(
        provider, "_uzi_cancellation", None
    )


def provider_deadline(provider: object) -> float | None:
    return provider._uzi_deadline_at if isinstance(provider, _ControlledProvider) else getattr(
        provider, "_uzi_deadline_at", None
    )


def _provider_progress(provider: object) -> object:
    return provider._uzi_progress_callback if isinstance(provider, _ControlledProvider) else getattr(
        provider, "_uzi_progress_callback", None
    )


class ModelCacheIdentity(NamedTuple):
    workspace_root: Path | str
    provider_name: str
    model: str
    settings: object

    @property
    def reasoning_effort(self) -> str:
        # Only qualitative cache keys include this optional field.
        settings = self.settings
        return str(settings.codex_reasoning_effort if isinstance(settings, Settings) else getattr(
            settings, "codex_reasoning_effort", ""
        ))


def model_cache_identity(provider: object) -> ModelCacheIdentity | None:
    settings = provider_settings(provider)
    cache: ModelCacheIdentity | None
    if isinstance(settings, Settings):
        cache = ModelCacheIdentity(
            settings.workspace_root, str(settings.provider_name), str(settings.default_model), settings
        )
    else:
        # No disk cache for external providers without an explicit workspace.
        root = getattr(settings, "workspace_root", None)
        cache = None if root is None else ModelCacheIdentity(
            root, str(getattr(settings, "provider_name", "")), str(getattr(settings, "default_model", "")), settings
        )
    return cache


def _earliest_deadline(*deadlines: float | None) -> float | None:
    return min((deadline for deadline in deadlines if deadline is not None), default=None)


def with_uzi_request_control(provider: Any, *, cancellation: Event | None = None,
                             deadline_at: float | None = None, progress_callback: Any = None) -> Any:
    """Share immutable per-run control with all nested stage threads."""
    if provider is None:
        return None
    return _ControlledProvider(provider, cancellation, deadline_at, progress_callback)


def resolve_uzi_llm_worker_count(provider: Any, task_count: int, *, ceiling: int) -> int:
    """Bound one parallel UZI stage by tasks, stage policy, and provider settings."""
    settings = provider_settings(provider)
    configured = settings.uzi_llm_max_concurrency if isinstance(settings, Settings) else getattr(
        settings, "uzi_llm_max_concurrency", ceiling
    )
    try:
        limit = int(configured)
    except (TypeError, ValueError):
        limit = ceiling
    return max(1, min(task_count or 1, ceiling, max(limit, 1)))


def submit_uzi_stage(executor: Any, function: Any, *args: Any, **kwargs: Any) -> Any:
    """Start the existing stage budget at submission, including executor wait.

    Calls and output repairs inside this worker share one dispatch origin.
    Reset even on failure so reused threads cannot inherit another stock's age.
    """
    submitted_at = monotonic()

    @wraps(function)
    def run(*call_args: Any, **call_kwargs: Any) -> Any:
        token = _STAGE_DISPATCH.set((submitted_at, monotonic()))
        try:
            return function(*call_args, **call_kwargs)
        finally:
            _STAGE_DISPATCH.reset(token)

    return executor.submit(copy_context().run, run, *args, **kwargs)


def resolve_uzi_llm_request_timeout(
    provider: Any,
    *,
    research_profile: str | None = None,
    uzi_stage: str | None = None,
) -> float:
    """Resolve the bounded request budget for one UZI model stage."""

    settings = provider_settings(provider)
    if isinstance(settings, Settings):
        timeout_seconds = float(settings.uzi_llm_request_timeout_seconds)
        match str(research_profile or "").strip().lower():
            case "lite":
                timeout_seconds = float(settings.uzi_llm_lite_request_timeout_seconds)
            case "medium":
                timeout_seconds = float(settings.uzi_llm_medium_request_timeout_seconds)
            case "deep":
                timeout_seconds = float(settings.uzi_llm_deep_request_timeout_seconds)
        if str(uzi_stage or "").startswith("buy_zone_"):
            timeout_seconds = min(timeout_seconds, float(settings.uzi_llm_buy_zone_request_timeout_seconds))
    else:
        timeout_seconds = _external_timeout(settings, research_profile, uzi_stage)
    if timeout_seconds <= 0:
        raise ValueError("UZI LLM request timeout must be positive")
    return timeout_seconds


def _external_timeout(settings: object, research_profile: str | None, uzi_stage: str | None) -> float:
    # An injected provider can supply only selected per-profile budgets.
    fallback = float(
        getattr(
            settings,
            "uzi_llm_request_timeout_seconds",
            DEFAULT_UZI_LLM_REQUEST_TIMEOUT_SECONDS,
        )
    )
    normalized_profile = str(research_profile or "").strip().lower()
    setting_name = {
        "lite": "uzi_llm_lite_request_timeout_seconds",
        "medium": "uzi_llm_medium_request_timeout_seconds",
        "deep": "uzi_llm_deep_request_timeout_seconds",
    }.get(normalized_profile)
    if setting_name is None:
        timeout_seconds = fallback
    else:
        timeout_seconds = float(
            getattr(
                settings,
                setting_name,
                DEFAULT_UZI_LLM_PROFILE_REQUEST_TIMEOUT_SECONDS[normalized_profile],
            )
        )
    if str(uzi_stage or "").startswith("buy_zone_"):
        buy_zone_ceiling = float(
            getattr(
                settings,
                "uzi_llm_buy_zone_request_timeout_seconds",
                DEFAULT_UZI_LLM_BUY_ZONE_REQUEST_TIMEOUT_SECONDS,
            )
        )
        timeout_seconds = min(timeout_seconds, buy_zone_ceiling)
    return timeout_seconds


class _RequestPolicy(NamedTuple):
    timeout: float
    concurrency: int
    retries: int
    retry_base: float
    retry_max: float


def _parse_request_policy(provider: Any, profile: str | None, stage: str | None) -> _RequestPolicy:
    # External model providers may supply only part of the request policy.
    settings = provider_settings(provider)
    timeout_seconds = resolve_uzi_llm_request_timeout(
        provider,
        research_profile=profile,
        uzi_stage=stage,
    )
    if isinstance(settings, Settings):
        max_concurrency = int(settings.uzi_llm_max_concurrency)
        transient_retries = min(2, int(settings.uzi_llm_transient_retries))
        retry_base_seconds = float(settings.uzi_llm_retry_base_seconds)
        retry_max_seconds = float(settings.uzi_llm_retry_max_seconds)
    else:
        max_concurrency = int(getattr(settings, "uzi_llm_max_concurrency", DEFAULT_UZI_LLM_MAX_CONCURRENCY))
        transient_retries = min(2, int(getattr(settings, "uzi_llm_transient_retries", DEFAULT_UZI_LLM_TRANSIENT_RETRIES)))
        retry_base_seconds = float(getattr(settings, "uzi_llm_retry_base_seconds", DEFAULT_UZI_LLM_RETRY_BASE_SECONDS))
        retry_max_seconds = float(getattr(settings, "uzi_llm_retry_max_seconds", DEFAULT_UZI_LLM_RETRY_MAX_SECONDS))
    if max_concurrency <= 0:
        raise ValueError("uzi_llm_max_concurrency must be positive")
    if transient_retries < 0:
        raise ValueError("uzi_llm_transient_retries must not be negative")
    if retry_base_seconds <= 0 or retry_max_seconds < retry_base_seconds:
        raise ValueError("UZI retry delays require 0 < base_seconds <= max_seconds")
    return _RequestPolicy(
        timeout_seconds, max_concurrency, transient_retries, retry_base_seconds, retry_max_seconds
    )


def _parse_call_parameters(parse: Callable[..., Any]) -> tuple[inspect.Parameter, ...]:
    try:
        parameters = tuple(inspect.signature(parse).parameters.values())
    except (TypeError, ValueError):
        # Opaque callables receive only their existing core arguments.
        parameters = ()
    return parameters


def _supports(parameters: tuple[inspect.Parameter, ...], name: str) -> bool:
    return any(p.name == name or p.kind is inspect.Parameter.VAR_KEYWORD for p in parameters)


def _set_provider_options(
    parameters: tuple[inspect.Parameter, ...], options: dict[str, object], cancellation: Event | None
) -> None:
    if _supports(parameters, "cancellation"):
        options["cancellation"] = cancellation
    for key in ("reasoning_effort", "validation_context"):
        if key in options and not _supports(parameters, key):
            options.pop(key)
    if _supports(parameters, "max_retries"):
        # UZI owns recovery, while stream reconnection shares the original wall deadline.
        options["max_retries"] = 0


def _parse_execution_metadata(provider: object) -> dict[str, object]:
    # Providers can omit execution metadata. Only pass through the declared fields.
    metadata = provider_metadata(provider)
    result: dict[str, object] = {}
    if isinstance(metadata, dict):
        keys = (
            "provider",
            "model",
            "reasoning_effort",
            "sdk_version",
            "runtime_version",
            "transport_version",
            "adapter_source_hash",
            "isolation_hash",
            "thread_id",
            "turn_id",
            "status",
        )
        result = {f"sdk_{key}": metadata[key] for key in keys if isinstance(metadata.get(key), str)}
        if isinstance(metadata.get("frozen_read_audit"), dict):
            result["frozen_read_audit"] = metadata["frozen_read_audit"]
        if isinstance(metadata.get("request_trace"), dict):
            result["sdk_request_trace"] = metadata["request_trace"]
    return result


class _StageRequest:
    """Share one wall deadline across admission, transport and existing retries."""

    def __init__(
        self,
        provider: Any,
        policy: _RequestPolicy,
        stage: str | None,
        cancellation: Event | None,
        deadline_at: float | None,
        callback: object,
        parse: Callable[..., Any],
        options: dict[str, object],
    ) -> None:
        self.provider = provider
        self.policy = policy
        self.stage = stage
        self.cancellation = cancellation
        self.callback = callback
        self.parse = parse
        self.options = options
        if type(provider) is CodexProvider:
            self.supports_timeout = True
            options["cancellation"] = cancellation
            options["max_retries"] = 0
            supports_deadline = True
        else:
            # Injected subclasses and proxies can expose a reduced call signature.
            parameters = _parse_call_parameters(parse)
            self.supports_timeout = _supports(parameters, "timeout_seconds")
            _set_provider_options(parameters, options, cancellation)
            supports_deadline = _supports(parameters, "deadline_at")
        self.started = monotonic()
        dispatch = _STAGE_DISPATCH.get()
        self.stage_started = dispatch[0] if dispatch is not None else self.started
        self.executor_wait = max(dispatch[1] - dispatch[0], 0) if dispatch is not None else 0.0
        limit = self.stage_started + 2 * policy.timeout
        self.deadline = min(deadline_at, limit) if deadline_at is not None else limit
        # Count executor wait towards admission. Earlier validation consumes stage time only.
        self.queue_deadline = min(
            self.deadline, self.started + max(policy.timeout - self.executor_wait, 0)
        )
        if supports_deadline:
            options["deadline_at"] = self.deadline
        self.semaphore = uzi_request_semaphore(policy.concurrency)
        self.owner = provider._uzi_request_owner if isinstance(provider, _ControlledProvider) else None
        self.request_id = uuid4().hex
        self.queue_seconds = 0.0
        self.http_seconds = 0.0
        self.backoff_seconds = 0.0
        self.failure: dict[str, object] = {}
        self.execution: dict[str, object] = {}

    def _emit(self, phase: str, attempt: int) -> None:
        timing = {
            "queue_seconds": round(self.queue_seconds, 3),
            "http_seconds": round(self.http_seconds, 3),
            "backoff_seconds": round(self.backoff_seconds, 3),
            "total_seconds": round(monotonic() - self.started, 3),
            "executor_wait_seconds": round(self.executor_wait, 3),
            "stage_elapsed_seconds": round(monotonic() - self.stage_started, 3),
            "local_request_id": self.request_id,
            "remaining_budget_seconds": round(max(self.deadline - monotonic(), 0), 3),
            **self.failure,
            **self.execution,
        }
        _LOGGER.info(
            "UZI model request: stage=%s phase=%s attempt=%s timing=%s",
            self.stage,
            phase,
            attempt,
            timing,
        )
        if callable(self.callback):
            try:
                self.callback(
                    {
                        "stage": self.stage,
                        "request_phase": phase,
                        "request_attempt": attempt,
                        "request_timing": timing,
                    }
                )
            except Exception as exc:  # noqa: BLE001 - Observer failure cannot consume the request retry budget.
                record_runtime_failure("uzi.request_progress", exc)

    def _admit(self, attempt: int) -> None:
        try:
            check_uzi_request_control(self.cancellation, self.deadline)
        except (UziRequestCancelled, UziRequestDeadline) as exc:
            self._emit(
                "cancelled" if isinstance(exc, UziRequestCancelled) else "stage_deadline", attempt
            )
            raise
        self.failure = {}
        self.execution = {}
        queued = monotonic()
        self._emit("queued", attempt)
        try:
            self.semaphore.acquire(self.cancellation, self.queue_deadline, owner=self.owner)
        except UziRequestDeadline as exc:
            self.queue_seconds += monotonic() - queued
            self._emit("queue_timeout", attempt)
            raise UziRequestDeadline("llm_queue_timeout") from exc
        except UziRequestCancelled:
            self.queue_seconds += monotonic() - queued
            self._emit("cancelled", attempt)
            raise
        self.queue_seconds += monotonic() - queued

    def _record_error(self, exc: Exception) -> str:
        record_runtime_failure("uzi.model_request", exc)
        kind = model_failure_kind(exc)
        self.failure = {"failure_kind": kind}
        if kind in {"llm_provider_unavailable", "llm_transport_timeout"}:
            self.failure.update(_provider_error_metadata(exc))
            self.failure["provider_retryable"] = _is_transient_upstream_failure(exc)
        return kind

    def _backoff(self, attempt: int, attempt_error: Exception) -> None:
        delay = min(self.policy.retry_max, self.policy.retry_base * (2 ** (attempt - 1)))
        jitter = min(delay * 0.25, 5.0) * random()
        started = monotonic()
        # Respect Retry-After even above the local cap, up to the shared deadline.
        delay = max(delay + jitter, cast(float, self.failure.get("retry_after_seconds", 0)))
        delay = min(delay, max(self.deadline - monotonic(), 0))
        self._emit("backoff", attempt)
        if self.cancellation is not None:
            self.cancellation.wait(delay)
        else:
            sleep(delay)
        self.backoff_seconds += monotonic() - started
        try:
            check_uzi_request_control(self.cancellation, self.deadline)
        except (UziRequestCancelled, UziRequestDeadline) as exc:
            self._emit(
                "cancelled" if isinstance(exc, UziRequestCancelled) else "stage_deadline", attempt
            )
            raise exc from attempt_error
        self.queue_deadline = min(self.deadline, monotonic() + self.policy.timeout)

    def run(self) -> Any:
        for attempt in range(1, self.policy.retries + 2):
            self._admit(attempt)
            started: float | None = None
            phase = "failed"
            try:
                check_uzi_request_control(self.cancellation, self.deadline)
                self._emit("requesting", attempt)
                # Progress persistence may block. Exclude it from provider time and recheck the deadline.
                check_uzi_request_control(self.cancellation, self.deadline)
                if self.supports_timeout:
                    self.options["timeout_seconds"] = min(
                        self.policy.timeout, self.deadline - monotonic()
                    )
                started = monotonic()
                result = self.parse(**self.options)
                check_uzi_request_control(self.cancellation, self.deadline)
            except (LLMProviderError, OSError, RuntimeError, ValueError, TypeError, LookupError) as exc:
                error = exc
                if self._record_error(exc) == "llm_cancelled":
                    phase = "cancelled"
                if attempt > self.policy.retries or not _is_transient_upstream_failure(exc):
                    raise
            else:
                phase = "completed"
                return result
            finally:
                if started is not None:
                    self.http_seconds += monotonic() - started
                    self.execution = _parse_execution_metadata(self.provider)
                self.semaphore.release(owner=self.owner)
                self._emit(phase, attempt)
            self._backoff(attempt, error)
        raise AssertionError("unreachable UZI request retry state")


def parse_uzi_structured(
    provider: Any,
    *,
    research_profile: str | None = None,
    uzi_stage: str | None = None,
    cancellation: Event | None = None,
    deadline_at: float | None = None,
    progress_callback: Any = None,
    **kwargs: Any,
) -> Any:
    """Run a UZI structured request with its dedicated long-form budget.

    Test and alternative providers are allowed to expose the older ``parse``
    signature.  The timeout override is only supplied when the provider
    explicitly accepts it (or accepts arbitrary keyword arguments).
    """

    cancellation = cancellation or provider_cancellation(provider)
    deadline_at = _earliest_deadline(deadline_at, provider_deadline(provider))
    progress_callback = progress_callback or _provider_progress(provider)
    # Every UZI call gets a stage deadline below, including direct data-center
    # calls with no parent control. Always use an owned, cancellable transport
    # when supported so that this deadline actually reaches the live request.
    if type(provider) is CodexProvider:
        parse = provider.parse_cancellable
    else:
        # External providers and forwarding proxies can be parse-only.
        cancellable = getattr(provider, "parse_cancellable", None)
        parse = cancellable if callable(cancellable) else provider.parse
    policy = _parse_request_policy(provider, research_profile, uzi_stage)
    return _StageRequest(
        provider, policy, uzi_stage, cancellation, deadline_at, progress_callback, parse, kwargs
    ).run()


def _is_transient_upstream_failure(exc: Exception) -> bool:
    if model_failure_kind(exc) != "llm_provider_unavailable":
        return False
    status_retryable = _status_retryable(_provider_error_metadata(exc))
    if status_retryable is not None:
        return status_retryable
    detail = f"{exc.__class__.__name__}: {exc}".lower()
    if any(code in detail for code in ("error code: 502", "error code: 503", "error code: 504")):
        return True
    if "timeout" in detail or "timed out" in detail:
        return False
    return any(
        marker in detail
        for marker in (
            "apiconnectionerror",
            "connection error",
            "connection reset",
            "connection aborted",
            "remote disconnected",
            "server disconnected",
            "unexpected_eof",
            "eof occurred",
            "ssl: unexpected_eof",
            "bad gateway",
            "service unavailable",
            "upstream_error",
            "upstream request failed",
        )
    )


def uzi_request_semaphore(limit: int) -> _RequestLimiter:
    with _SEMAPHORE_LOCK:
        semaphore = _SEMAPHORES.get(limit)
        if semaphore is None:
            semaphore = _RequestLimiter(limit)
            _SEMAPHORES[limit] = semaphore
        return semaphore


__all__ = [
    "DEFAULT_UZI_LLM_BUY_ZONE_REQUEST_TIMEOUT_SECONDS",
    "DEFAULT_UZI_LLM_MAX_CONCURRENCY",
    "DEFAULT_UZI_LLM_PROFILE_REQUEST_TIMEOUT_SECONDS",
    "DEFAULT_UZI_LLM_REQUEST_TIMEOUT_SECONDS",
    "DEFAULT_UZI_LLM_RETRY_BASE_SECONDS",
    "DEFAULT_UZI_LLM_RETRY_MAX_SECONDS",
    "DEFAULT_UZI_LLM_TRANSIENT_RETRIES",
    "UziFactualEvidenceValidationError",
    "UziQualitativeValidationError",
    "UziRequestCancelled",
    "UziRequestDeadline",
    "check_uzi_request_control",
    "collect_exception_chain",
    "model_failure_record",
    "parse_uzi_structured",
    "resolve_uzi_llm_request_timeout",
    "resolve_uzi_llm_worker_count",
    "submit_uzi_stage",
    "uzi_request_semaphore",
    "with_uzi_request_control",
]
