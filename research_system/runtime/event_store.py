from __future__ import annotations

import hashlib
import json
import os
import sys
from collections.abc import Iterable, Iterator, Mapping
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
from functools import wraps
from pathlib import Path
from threading import RLock
from time import monotonic
from typing import TYPE_CHECKING, Any, Protocol
from urllib.parse import urlsplit, urlunsplit
from uuid import uuid4

from research_system.common.failures import record_runtime_failure
from research_system.runtime.storage.jsonl import append_jsonl

if TYPE_CHECKING:
    from research_system.contracts.native_fields import FieldRegistry


_LOCK_GUARD = RLock()
_EVENT_LOCKS: dict[Path, RLock] = {}


def append_canonical_event(path: Path, event: dict) -> dict:
    """Append one event and allocate the next sequence for that Run stream."""
    resolved = Path(path).resolve()
    with _LOCK_GUARD:
        lock = _EVENT_LOCKS.setdefault(resolved, RLock())
    with lock, _file_lock(resolved.with_name(f".{resolved.name}.lock")):
        payload = dict(event)
        # Reading and decoding the entire JSONL stream made append O(N): large
        # Agent OS runs consequently became O(N^2) and spent most of their
        # deadline replaying old events.  The sidecar is the fast path, while
        # the last durable line keeps multi-process and crash recovery honest.
        sequence_path = resolved.with_name(f".{resolved.name}.sequence")
        current = max(
            _read_sequence(sequence_path),
            _last_event_sequence(resolved),
        )
        next_sequence = current + 1
        payload["sequence"] = next_sequence
        append_jsonl(resolved, payload)
        _write_sequence(sequence_path, next_sequence)
        return payload


def _read_sequence(path: Path) -> int:
    try:
        return max(int(path.read_text(encoding="utf-8").strip() or 0), 0)
    except (OSError, TypeError, ValueError):
        return 0


def _write_sequence(path: Path, sequence: int) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(f"{path.name}.{os.getpid()}.tmp")
    temporary.write_text(str(sequence), encoding="utf-8")
    temporary.replace(path)


def _last_event_sequence(path: Path, *, chunk_size: int = 64 * 1024) -> int:
    """Read only the last valid JSONL record instead of replaying the stream."""

    try:
        with path.open("rb") as handle:
            handle.seek(0, os.SEEK_END)
            position = handle.tell()
            pending = b""
            while position > 0:
                size = min(chunk_size, position)
                position -= size
                handle.seek(position)
                pending = handle.read(size) + pending
                lines = pending.split(b"\n")
                candidates = lines if position == 0 else lines[1:]
                for raw in reversed(candidates):
                    if not raw.strip():
                        continue
                    try:
                        payload = json.loads(raw)
                        return max(int(payload.get("sequence") or 0), 0)
                    except (json.JSONDecodeError, TypeError, ValueError):
                        continue
                pending = lines[0]
    except OSError:
        return 0
    return 0


@contextmanager
def _file_lock(path: Path) -> Iterator[None]:
    """Hold an OS-level lock that is released when a worker exits."""
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a+b") as handle:
        handle.seek(0, os.SEEK_END)
        if handle.tell() == 0:
            handle.write(b"\0")
            handle.flush()
        handle.seek(0)
        if os.name == "nt":
            import msvcrt

            msvcrt.locking(handle.fileno(), msvcrt.LK_LOCK, 1)
        else:
            import fcntl

            fcntl.flock(handle.fileno(), fcntl.LOCK_EX)
        try:
            yield
        finally:
            if os.name == "nt":
                import msvcrt

                handle.seek(0)
                msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
            else:
                import fcntl

                fcntl.flock(handle.fileno(), fcntl.LOCK_UN)


# Optional, outbound-only instrumentation. Storage and dashboards belong to the
# external Collector/backend; canonical events above remain the business record.
_TELEMETRY: dict[str, Any] = {}
_SCOPE: ContextVar[dict[str, Any]] = ContextVar("cognitrade_telemetry", default={})
_USAGE: ContextVar[dict[str, Any] | None] = ContextVar("cognitrade_usage", default=None)
_TOKEN_KEYS = {
    "inputTokens": "input_tokens", "outputTokens": "output_tokens",
    "cachedInputTokens": "cached_input_tokens",
    "reasoningOutputTokens": "reasoning_output_tokens", "totalTokens": "total_tokens",
}


def configure_telemetry() -> bool:
    """Enable OTLP/HTTP via environment, without changing global OTel providers."""
    if _TELEMETRY:
        return True
    if os.getenv("COGNITRADE_OTEL_ENABLED", "").lower() not in {"1", "true", "yes"}:
        return False
    providers = []
    try:
        from opentelemetry.exporter.otlp.proto.http.trace_exporter import OTLPSpanExporter
        from opentelemetry.exporter.otlp.proto.http._log_exporter import OTLPLogExporter
        from opentelemetry.sdk.resources import Resource
        from opentelemetry.sdk.trace import TracerProvider
        from opentelemetry.sdk.trace.export import BatchSpanProcessor
        from opentelemetry.sdk.trace.sampling import ALWAYS_ON
        from opentelemetry.sdk._logs import LoggerProvider
        from opentelemetry.sdk._logs.export import BatchLogRecordProcessor

        resource = Resource.create({"service.name": os.getenv("OTEL_SERVICE_NAME", "cognitrade")})
        traces = TracerProvider(resource=resource, sampler=ALWAYS_ON)
        providers.append(traces)
        traces.add_span_processor(BatchSpanProcessor(OTLPSpanExporter(timeout=3)))
        logs = LoggerProvider(resource=resource)
        providers.append(logs)
        logs.add_log_record_processor(BatchLogRecordProcessor(
            OTLPLogExporter(timeout=3), max_queue_size=32768,
            max_export_batch_size=512, schedule_delay_millis=1000,
        ))
        _TELEMETRY.update(traces=traces, logs=logs,
                          tracer=traces.get_tracer("cognitrade.instrumentation", "1"),
                          logger=logs.get_logger("cognitrade.instrumentation", "1"))
        return True
    except Exception as exc:  # noqa: BLE001 - The optional OTLP providers must not prevent application startup.
        record_runtime_failure("telemetry.configure", exc)
        for provider in providers:
            try:
                provider.shutdown()
            except Exception as cleanup_error:  # noqa: BLE001 - Each partially configured exporter owns its own shutdown.
                record_runtime_failure("telemetry.rollback_provider", cleanup_error)
        return False


def shutdown_telemetry() -> None:
    state = dict(_TELEMETRY)
    _TELEMETRY.clear()
    for key in ("logs", "traces"):
        try:
            if key in state:
                state[key].force_flush(timeout_millis=3000)
                state[key].shutdown()
        except Exception as exc:  # noqa: BLE001 - One failed exporter must not prevent the other from flushing.
            record_runtime_failure("telemetry.flush_provider", exc)


def telemetry_enabled() -> bool:
    return bool(_TELEMETRY)


def telemetry_event(name: str, *, attributes: dict | None = None, body: dict | None = None) -> None:
    if not _TELEMETRY:
        return
    try:
        from opentelemetry._logs import SeverityNumber

        attrs = {**_SCOPE.get(), **(attributes or {}), "event": name, "schema_version": "1"}
        attrs = {f"cognitrade.{k}": v for k, v in attrs.items()
                 if v is not None and isinstance(v, (str, bool, int, float))}
        _TELEMETRY["logger"].emit(
            event_name=name, severity_number=SeverityNumber.INFO,
            attributes=attrs, body=json.dumps(body or {}, ensure_ascii=False, default=str),
        )
    except Exception as exc:  # noqa: BLE001 - Exporter I/O must not change a successful collection or report.
        record_runtime_failure("telemetry.emit", exc)


@contextmanager
def telemetry_span(name: str, **attributes: Any) -> Iterator[dict]:
    result: dict[str, Any] = {}
    if not _TELEMETRY:
        yield result
        return
    from opentelemetry import context, trace

    span = None
    token = None
    scope = _SCOPE.set({**_SCOPE.get(), **attributes})
    started = monotonic()
    try:
        try:
            span = _TELEMETRY["tracer"].start_span(name)
            token = context.attach(trace.set_span_in_context(span))
        except Exception as exc:  # noqa: BLE001 - Starting a provider span is independent of the observed task.
            record_runtime_failure("telemetry.start_span", exc)
        telemetry_event(f"{name}.started")
        completed = False
        try:
            yield result
            result.setdefault("outcome", "completed")
            completed = True
        finally:
            if not completed:
                result.update(outcome="failed", error_type=type(sys.exception()).__name__)
            result["duration_seconds"] = round(monotonic() - started, 6)
            telemetry_event(name, attributes=result)
            if span is not None:
                try:
                    span.set_attributes({f"cognitrade.{k}": v
                                         for k, v in {**_SCOPE.get(), **result}.items()
                                         if v is not None and isinstance(v, (str, bool, int, float))})
                    if result.get("outcome") == "failed":
                        span.set_status(trace.StatusCode.ERROR)
                    span.end()
                except Exception as exc:  # noqa: BLE001 - Exporter finalization cannot replace a business exception.
                    record_runtime_failure("telemetry.end_span", exc)
    finally:
        if token is not None:
            try:
                context.detach(token)
            except Exception as exc:  # noqa: BLE001 - A broken provider must not prevent restoration of the caller scope.
                record_runtime_failure("telemetry.detach", exc)
        _SCOPE.reset(scope)


def trace_collection(function):
    """Job IDs link collection and later report inputs without one long trace."""
    @wraps(function)
    def traced(self, job_id, *args, **kwargs):
        with telemetry_span("collection.execute", operation="collection", job_id=job_id) as observation:
            result = function(self, job_id, *args, **kwargs)
            # Coordinators persist domain failures internally; returning alone
            # is not evidence that the collection job succeeded.
            observation["outcome"] = "returned"
            return result
    return traced


@contextmanager
def report_telemetry(*, run_id: str, request: Any, resume: bool = False):
    manifest = (getattr(request, "slots", None) or {}).get("report_data_manifest") or {}
    with telemetry_span("report.generate", operation="report", run_id=run_id, resume=resume,
                        manifest_id=manifest.get("manifest_id") or manifest.get("id"),
                        manifest_hash=manifest.get("manifest_hash")) as result:
        usage = {"lock": RLock(), "calls": 0, "unknown_calls": 0, "partial_calls": 0,
                 "input_snapshot_count": 0, "missing_input_field_count": 0, "reported_gap_count": 0,
                 **{key: 0 for key in _TOKEN_KEYS.values()}}
        token = _USAGE.set(usage)
        try:
            if telemetry_enabled():
                try:
                    observe_report_inputs(request)
                except Exception as exc:  # noqa: BLE001 - Report input observation is an independent instrumentation task.
                    record_runtime_failure("telemetry.report_inputs", exc)
                    result["input_observation_complete"] = False
            yield result
        finally:
            with usage["lock"]:
                result.update({k: v for k, v in usage.items() if k != "lock"})
            result["usage_complete"] = not (usage["unknown_calls"] or usage["partial_calls"])
            result["usage_scope"] = "execution_attempt"
            result["field_contract_version"] = "3"
            _USAGE.reset(token)


def record_codex_usage(metadata: dict, result: dict) -> None:
    """Each transport owns a fresh ephemeral thread: count its final total ONCE."""
    if not telemetry_enabled():
        return
    try:
        _record_codex_usage(metadata, result)
    except (AttributeError, TypeError, KeyError) as exc:
        record_runtime_failure("telemetry.token_usage", exc)
        # Invalid transport metadata cannot provide a trustworthy token total.
        result["usage_state"] = "unknown"
        aggregate = _USAGE.get()
        if aggregate is not None:
            with aggregate["lock"]:
                aggregate["calls"] += 1
                aggregate["unknown_calls"] += 1


def _record_codex_usage(metadata: dict, result: dict) -> None:
    raw = (metadata.get("usage") or metadata.get("request_trace", {}).get("token_usage") or {}).get("total") or {}
    tokens = {target: raw[key] for key, target in _TOKEN_KEYS.items()
              if type(raw.get(key)) is int and raw[key] >= 0}
    # Cached input and reasoning output are subsets, never added to total.
    if "input_tokens" in tokens and "output_tokens" in tokens:
        tokens.setdefault("total_tokens", tokens["input_tokens"] + tokens["output_tokens"])
    state = ("complete" if metadata.get("status") == "completed" else "partial") if (
        "input_tokens" in tokens and "output_tokens" in tokens) else "unknown"
    result.update(tokens, usage_state=state, provider_status=metadata.get("status", "unknown"),
                  model=metadata.get("model"), codex_thread_id=metadata.get("thread_id"),
                  codex_turn_id=metadata.get("turn_id"))
    aggregate = _USAGE.get()
    if aggregate is not None:
        with aggregate["lock"]:
            aggregate["calls"] += 1
            aggregate["unknown_calls"] += state == "unknown"
            aggregate["partial_calls"] += state == "partial"
            for key, value in tokens.items():
                aggregate[key] += value


def safe_source_url(value: Any) -> str | None:
    """Never export credentials, query tokens, or document contents."""
    if not isinstance(value, str):
        return None
    try:
        url = urlsplit(value)
        if url.scheme not in {"https", "http"} or not url.hostname:
            return None
        return urlunsplit((url.scheme, url.hostname, url.path, "", ""))
    except ValueError:
        return None


def _native_field_contracts() -> tuple[FieldRegistry, tuple[str | None, ...], str]:
    """Share the pinned native declarations with ingestion validation."""
    from research_system.contracts.native_fields import native_field_contracts

    return native_field_contracts()


class _RowRequirement(Protocol):
    @property
    def path(self) -> str: ...

    @property
    def item_required_keys(self) -> tuple[str, ...]: ...


_FieldClass = tuple[str, str, str, str, str]
_SourceMeta = tuple[dict[str, object], str, str, str]


class _SourceBindings:
    def __init__(self, field_sources: Mapping[str, object], origin: object) -> None:
        self.field_sources = field_sources
        self.default_origin = origin
        self.has_indexed_source = any(
            any(part.isdigit() for part in str(key).split(".")) for key in field_sources
        )
        self.source_path_cache: dict[tuple[str, str], str | None] = {}
        self.source_meta_cache: dict[str | None, _SourceMeta] = {}

    def resolve(self, path: str, schema: str, canonical: str) -> str | None:
        if not self.field_sources:
            return None
        if self.has_indexed_source:
            return self.find_source((path, schema, canonical))
        key = (schema, canonical)
        if key not in self.source_path_cache:
            self.source_path_cache[key] = self.find_source(key)
        return self.source_path_cache[key]

    def find_source(self, paths: tuple[str, ...]) -> str | None:
        candidates = list(paths)
        for depth in range(1, max(candidate.count(".") for candidate in paths) + 1):
            candidates.extend(
                candidate.rsplit(".", depth)[0] for candidate in paths if candidate.count(".") >= depth
            )
        return next(
            (candidate for candidate in (*candidates, "$") if candidate in self.field_sources), None
        )

    def metadata(self, source_path: str | None) -> _SourceMeta:
        cached = self.source_meta_cache.get(source_path)
        if cached is not None:
            return cached
        declared = self.field_sources.get(source_path) if source_path is not None else None
        origin = self.default_origin
        source: dict[str, object] = {}
        if isinstance(declared, str):
            source["provider"] = declared
            if source_path not in {None, "$"} and origin != "manual":
                origin = "provider"
        elif isinstance(declared, dict):
            for key in ("provider", "origin", "evidence_ids", "source_snapshot_ids", "derived_at"):
                if key in declared:
                    source[key] = declared[key]
            source["source_url"] = safe_source_url(declared.get("source_url") or declared.get("url"))
            if declared.get("origin") in {"provider", "manual", "derived"}:
                origin = declared["origin"]
            elif declared.get("derived_at") or declared.get("source_snapshot_ids"):
                origin = "derived"
        origins: dict[object, str] = {"provider": "direct", "derived": "derived", "manual": "manual"}
        origin_type = origins.get(origin, "unknown")
        source_json = json.dumps(source, sort_keys=True, default=str)
        source_fingerprint = hashlib.sha256((source_json + origin_type).encode()).hexdigest()
        meta = (source, origin_type, source_json, source_fingerprint)
        self.source_meta_cache[source_path] = meta
        return meta


@dataclass
class _FieldRules:
    payload: Mapping[str, object]
    attributes: dict[str, object]
    native_prefix: str
    native_data: dict[str, object]
    native_required: set[str]
    native_optional: set[str]
    host_required: set[str]
    host_rows: set[str]
    contract_roots: set[str]
    disclosure: bool
    sentinels: set[str | None]
    reported_gaps: set[str] | None
    native_allowed_empty: dict[str, str]
    allowed_empty: Mapping[str, str]
    unretained_empty: bool
    row_requirements: Iterable[_RowRequirement]
    root_matches_native_cache: dict[str, bool] = field(default_factory=dict)
    classify_cache: dict[str, _FieldClass] = field(default_factory=dict)

    def matches_native(self, key_name: str) -> bool:
        cached = self.root_matches_native_cache.get(key_name)
        if cached is None:
            cached = (
                key_name in self.native_data
                and key_name in self.payload
                and self.payload[key_name] == self.native_data[key_name]
            )
            self.root_matches_native_cache[key_name] = cached
        return cached

    def is_empty(self, value: object) -> bool:
        if value is None:
            return True
        if isinstance(value, str):
            stripped = value.strip()
            return not stripped or stripped in self.sentinels
        return isinstance(value, (list, tuple, set, dict)) and len(value) == 0

    def layer(self, root: str, canonical: str, in_native: bool) -> str:
        layer = "native" if in_native else "normalized"
        if root == "_series_points":
            layer = "series"
        elif root in {"raw", "_uzi_raw_result", "_market_data_audit"} and not in_native:
            layer = "raw"
        elif self.native_prefix and root not in self.host_required and self.matches_native(root):
            # Report transport can repeat the same native fact at its root.
            layer = "raw"
        if self.native_prefix and in_native:
            native_root = canonical.split(".", 1)[0]
            if (
                native_root in self.host_required
                and native_root not in self.native_required
                and native_root not in self.native_optional
                and self.matches_native(native_root)
            ):
                # Keep the declared ingestion view visible; this exact
                # native-wrapper copy adds no independent contract fact.
                layer = "raw"
        return layer

    def classify(self, schema: str) -> _FieldClass:
        cached = self.classify_cache.get(schema)
        if cached is not None:
            return cached
        root = schema.split(".", 1)[0]
        in_native = not self.native_prefix or schema.startswith(self.native_prefix)
        canonical = schema[len(self.native_prefix) :] if self.native_prefix and in_native else schema
        layer = self.layer(root, canonical, in_native)
        logical = canonical
        for prefix in ("_uzi_raw_result.data.", "raw."):
            if logical.startswith(prefix):
                logical = logical[len(prefix) :]
                break
        if self.disclosure and root in {
            "availability",
            "reason_code",
            "message",
            "excluded_from_scoring",
        }:
            result = ("metadata", "metadata", "none", layer, canonical)
        elif root in {
            "data_gap",
            "data_gaps",
            "missing_fields",
            "degrade_reason",
            "_uzi_execution",
            "_uzi_symbol_route_failed",
        }:
            result = ("diagnostic", "diagnostic", "none", layer, canonical)
        elif schema.startswith("_uzi_raw_result.") and not schema.startswith("_uzi_raw_result.data."):
            member = schema.split(".")[1]
            role = (
                "diagnostic"
                if member in {"error", "errors", "_timeout", "fallback", "_pipeline", "data_gaps"}
                else "metadata"
            )
            result = (role, role, "none", "raw", canonical)
        elif logical.startswith("price_evidence.") and logical.split(".")[1] in {
            "error_reason",
            "errors",
            "retryable",
            "status",
        }:
            result = ("diagnostic", "diagnostic", "none", layer, canonical)
        elif (
            logical == "history.adjust"
            or (root.startswith("_uzi_") and root != "_uzi_raw_result")
            or root in {"availability", "quality_status"}
        ):
            result = ("metadata", "metadata", "none", layer, canonical)
        elif in_native and canonical in self.native_required:
            result = ("data", "required", "native_uzi", layer, canonical)
        elif in_native and canonical in self.native_optional:
            result = ("data", "optional", "native_uzi", layer, canonical)
        elif schema in self.host_required or schema in self.host_rows:
            result = ("data", "required", "ingestion", layer, canonical)
        else:
            result = ("data", "unknown", "none", layer, canonical)
        self.classify_cache[schema] = result
        return result


def _set_empty_policy(
    attributes: dict[str, object], dimension: str | None, native_data: dict[str, object]
) -> None:
    if dimension == "16_lhb":
        attributes["empty_value_policy"] = "lhb_query_proof_v1"
    elif dimension == "15_events" and isinstance(native_data.get("events_query_coverage"), dict):
        attributes["empty_value_policy"] = "events_query_proof_v1"
    elif dimension == "11_governance" and isinstance(native_data.get("insider_trades_coverage"), dict):
        attributes["empty_value_policy"] = "governance_insider_proof_v1"


def _parse_gap_report(payload: Mapping[str, object], attributes: dict[str, object]) -> list[str] | None:
    envelope = payload.get("_uzi_raw_result")
    pipeline = envelope.get("_pipeline") if isinstance(envelope, dict) else None
    pipeline = pipeline if isinstance(pipeline, dict) else {}
    reported_gaps = pipeline.get("data_gaps")
    gaps = reported_gaps if isinstance(reported_gaps, list) else None
    attributes.update(
        native_gap_basis="contract_presence_projection",
        native_reported_quality=pipeline.get("quality"),
        native_reported_gaps_available=gaps is not None,
    )
    return gaps


def _read_field_contracts() -> tuple[FieldRegistry, tuple[str | None, ...], str]:
    try:
        contracts, sentinels, native_version = _native_field_contracts()
    except (
        ImportError,
        OSError,
        SyntaxError,
        StopIteration,
        AttributeError,
        TypeError,
        ValueError,
    ) as exc:
        record_runtime_failure("telemetry.field_contract", exc)
        # Registries without the optional native declarations still have their own field rules.
        contracts, sentinels, native_version = {}, (None, ""), "unavailable"
    return contracts, sentinels, native_version


def _parse_field_rules(
    payload: Mapping[str, object],
    context: Mapping[str, object],
    required_fields: Iterable[str],
    row_requirements: Iterable[_RowRequirement],
    allowed_empty_fields: Mapping[str, str] | None,
) -> _FieldRules:
    contracts, sentinels, native_version = _read_field_contracts()
    supplied = context.get("dimension")
    native_dimension = supplied in contracts
    dimension = supplied if isinstance(supplied, str) else None
    spec = (
        contracts[dimension]
        if not context.get("series_key") and dimension is not None and native_dimension
        else {}
    )
    native_required = set(spec.get("required", ()))
    native_optional = set(spec.get("optional", ()))
    attributes = {
        **context,
        "field_contract_version": "3",
        "native_contract_version": native_version,
        "field_observation_id": uuid4().hex,
    }
    disclosure = attributes.get("record_kind") == "gap_disclosure" or (
        payload.get("availability") == "historically_unavailable"
        and payload.get("excluded_from_scoring") is True
    )
    reported_gaps = _parse_gap_report(payload, attributes)
    from research_system.contracts.native_fields import (
        EVIDENCE_INSUFFICIENT,
        native_allowed_empty_fields,
        native_contract_data,
    )

    native_prefix, native_data = native_contract_data(payload)
    native_allowed_empty = (
        native_allowed_empty_fields(dimension, payload) if dimension is not None else {}
    )
    _set_empty_policy(attributes, dimension, native_data)
    # Strict verified-empty snapshots may have no retained native bytes.
    # A collection outcome alone cannot reconstruct absent native fields.
    unretained_empty = attributes.get("availability") == "verified_empty" and not payload
    # Neither normalized aliases nor extra row/count contracts can promote
    # a native optional/undeclared field to required, including old snapshots
    # re-observed under the current instrumentation version.
    host_required = set(required_fields) if not native_dimension and not unretained_empty else set()
    if native_dimension:
        row_requirements = ()
    if unretained_empty:
        native_required, native_optional = set(), set()
    host_rows = {f"{r.path}.*.{key}" for r in row_requirements for key in r.item_required_keys}
    native_declared = native_required | native_optional
    native_roots = {native_prefix + key for key in native_declared}
    contract_roots = native_roots | host_required
    reported_gaps_set = set(reported_gaps) if reported_gaps is not None else None
    return _FieldRules(
        payload=payload,
        attributes=attributes,
        native_prefix=native_prefix,
        native_data=native_data,
        native_required=native_required,
        native_optional=native_optional,
        host_required=host_required,
        host_rows=host_rows,
        contract_roots=contract_roots,
        disclosure=disclosure,
        sentinels={*sentinels, EVIDENCE_INSUFFICIENT},
        reported_gaps=reported_gaps_set,
        native_allowed_empty=native_allowed_empty,
        allowed_empty=allowed_empty_fields or {},
        unretained_empty=unretained_empty,
        row_requirements=row_requirements,
    )


@dataclass
class _FieldTotals:
    attributes: dict[str, object]
    source: dict[str, object]
    value_count: int = 0
    empty_count: int = 0
    missing_count: int = 0
    optional_missing_count: int = 0
    native_gap_count: int = 0
    allowed_empty_count: int = 0
    unknown_empty_count: int = 0
    states: set[str] = field(default_factory=set)
    statuses: set[str] = field(default_factory=set)
    reasons: set[str] = field(default_factory=set)

    def count(self, role: str, requirement: str, basis: str, state: str, reason: str | None) -> None:
        self.value_count += 1
        self.states.add(state)
        empty = state != "present"
        if empty:
            self.empty_count += 1
            if reason:
                self.allowed_empty_count += 1
                self.reasons.add(reason)
                self.statuses.add("allowed_empty")
                return
            if basis == "native_uzi":
                self.native_gap_count += 1
            if requirement == "required":
                self.missing_count += 1
                self.statuses.add("required_gap")
                return
            if requirement == "optional":
                self.optional_missing_count += 1
                self.statuses.add("optional_gap")
                return
            if requirement == "unknown":
                self.unknown_empty_count += 1
                self.statuses.add("unknown_empty")
                return
        self.statuses.add(role if role in {"diagnostic", "metadata"} else "present")

    def emit(self, context: dict[str, object]) -> None:
        priority = (
            "required_gap",
            "optional_gap",
            "unknown_empty",
            "allowed_empty",
            "diagnostic",
            "metadata",
            "present",
        )
        telemetry_event(
            "data.field",
            attributes={
                **context,
                **self.attributes,
                "value_count": self.value_count,
                "empty_count": self.empty_count,
                "missing_count": self.missing_count,
                "optional_missing_count": self.optional_missing_count,
                "native_gap_count": self.native_gap_count,
                "allowed_empty_count": self.allowed_empty_count,
                "unknown_empty_count": self.unknown_empty_count,
                "data_missing": bool(self.missing_count),
                "field_state": next(iter(self.states)) if len(self.states) == 1 else "mixed",
                "field_status": next(status for status in priority if status in self.statuses),
                "empty_allowed": bool(self.allowed_empty_count),
                "empty_reason": ",".join(sorted(self.reasons)),
            },
            body={"source": self.source},
        )


class _FieldObservation:
    def __init__(self, rules: _FieldRules, field_sources: Mapping[str, object]) -> None:
        self.rules = rules
        self.sources = _SourceBindings(field_sources, rules.attributes.get("origin", "unknown"))
        self.records: dict[tuple[str, str, str], _FieldTotals] = {}
        self.observed_paths: set[str] = set()
        self.track_observed_paths = bool(rules.row_requirements)

    def add(self, path: str, schema: str, value: object, absent: bool) -> None:
        if self.track_observed_paths:
            self.observed_paths.add(path)
        role, requirement, basis, layer, canonical = self.rules.classify(schema)
        source_path = self.sources.resolve(path, schema, canonical)
        source, origin_type, source_json, source_fingerprint = self.sources.metadata(source_path)
        state = "absent" if absent else "empty" if self.rules.is_empty(value) else "present"
        reason = None
        if not absent:
            # A host waiver cannot override a native requirement.
            reason = (
                self.rules.native_allowed_empty.get(canonical)
                if basis == "native_uzi"
                else self.rules.allowed_empty.get(schema)
            )
            if role == "metadata" and schema.endswith("history.adjust") and value == "":
                reason = "unadjusted_price_configuration"

        key = (schema, source_json, origin_type)
        row = self.records.get(key)
        if row is None:
            reported_gaps_set = self.rules.reported_gaps
            columns = {
                "field_path": schema,
                "canonical_field_path": canonical,
                "field_role": role,
                "field_requirement": requirement,
                "contract_basis": basis,
                "field_layer": layer,
                "native_reported_gap": (canonical in reported_gaps_set)
                if reported_gaps_set is not None and basis == "native_uzi"
                else None,
                "origin_type": origin_type,
                "source_fingerprint": source_fingerprint,
                "source_scope": "field"
                if source_path not in {None, "$"}
                else "snapshot"
                if source_path
                else "unknown",
                "source_binding": source_path,
                "provider": source.get("provider"),
                "origin_scope": "unknown"
                if origin_type == "unknown"
                else "field"
                if source_path not in {None, "$"}
                else "snapshot",
            }
            row = _FieldTotals(columns, source)
            self.records[key] = row
        row.count(role, requirement, basis, state, reason)

    def walk(self, value: object, path: str, schema: str) -> None:
        if schema in self.rules.contract_roots and isinstance(value, (dict, list)) and value:
            # Native validation examines the container, not each child.
            self.add(path, schema, value, absent=False)
        if isinstance(value, dict) and value:
            for key, child in value.items():
                self.walk(child, f"{path}.{key}".lstrip("."), f"{schema}.{key}".lstrip("."))
        elif isinstance(value, list) and value:
            for index, child in enumerate(value):
                self.walk(child, f"{path}.{index}", f"{schema}.*")
            # Heterogeneous rows are valid. Only declared required row keys
            # below produce absent observations; never union all row keys.
        else:
            self.add(path or "$", schema or "$", value, absent=False)

    def lookup(self, path: str) -> tuple[bool, object]:
        value: object = self.rules.payload
        for segment in path.split("."):
            if not isinstance(value, dict) or segment not in value:
                return False, None
            value = value[segment]
        return True, value

    def collect(self) -> None:
        if not self.rules.unretained_empty:
            self.walk(self.rules.payload, "", "")
        for path in sorted(self.rules.contract_roots):
            exists, _ = self.lookup(path)
            if not exists:
                self.add(path, path, None, absent=True)
        for requirement in self.rules.row_requirements:
            exists, rows = self.lookup(requirement.path)
            if exists and isinstance(rows, list):
                for index, row in enumerate(rows):
                    if isinstance(row, dict):
                        for key in requirement.item_required_keys:
                            path = f"{requirement.path}.{index}.{key}"
                            if key not in row and path not in self.observed_paths:
                                self.add(path, f"{requirement.path}.*.{key}", None, absent=True)

    def emit(self, evidence: Iterable[Mapping[str, object]]) -> None:
        attributes = self.rules.attributes
        records = self.records
        for record in records.values():
            record.emit(attributes)
        counts = {
            "missing_field_count": sum(bool(r.missing_count) for r in records.values()),
            "optional_missing_field_count": sum(
                bool(r.optional_missing_count) for r in records.values()
            ),
            "native_gap_field_count": sum(bool(r.native_gap_count) for r in records.values()),
            "unknown_empty_field_count": sum(bool(r.unknown_empty_count) for r in records.values()),
            "allowed_empty_field_count": sum(bool(r.allowed_empty_count) for r in records.values()),
        }
        aggregate = _USAGE.get()
        if attributes.get("usage") == "report_input" and aggregate is not None:
            with aggregate["lock"]:
                aggregate["missing_input_field_count"] += counts["missing_field_count"]
                for key in (
                    "optional_missing_field_count",
                    "native_gap_field_count",
                    "unknown_empty_field_count",
                ):
                    aggregate[key] = aggregate.get(key, 0) + counts[key]
        for proof in evidence:
            telemetry_event(
                "data.source",
                attributes={
                    **attributes,
                    "evidence_id": proof.get("id") or proof.get("evidence_id"),
                    "provider": proof.get("provider"),
                    "source_url": safe_source_url(proof.get("source_url") or proof.get("url")),
                    "source_kind": proof.get("source_kind"),
                    "evidence_hash": proof.get("content_hash"),
                },
            )
        telemetry_event(
            "data.snapshot",
            attributes={
                **attributes,
                **counts,
                "field_count": len(records),
                "data_missing": str(attributes.get("availability", "")).lower() == "data_gap"
                or counts["missing_field_count"] > 0,
            },
        )


def observe_data_fields(
    *,
    payload: dict[str, object],
    field_sources: Mapping[str, object],
    attributes: Mapping[str, object],
    evidence: Iterable[Mapping[str, object]] = (),
    required_fields: Iterable[str] = (),
    row_requirements: Iterable[_RowRequirement] = (),
    allowed_empty_fields: Mapping[str, str] | None = None,
) -> None:
    """Project UZI field gaps exclusively from the pinned native declarations.

    UZI validates declared top-level fields only; optional gaps still affect its
    quality. Unspecified children are unknown, never implicitly required. No
    field values are exported and telemetry cannot change the stored payload.
    Non-UZI registries retain their own explicit requirements.
    """
    if not telemetry_enabled():
        return
    try:
        rules = _parse_field_rules(
            payload, attributes, required_fields, row_requirements, allowed_empty_fields
        )
        observation = _FieldObservation(rules, field_sources)
        observation.collect()
        observation.emit(evidence)
    except Exception as exc:  # noqa: BLE001 - Field observation is isolated from snapshot persistence.
        record_runtime_failure("telemetry.project_fields", exc)


def observe_report_inputs(request: Any) -> None:
    slots = request.slots if isinstance(getattr(request, "slots", None), dict) else {}
    manifest = slots.get("report_data_manifest") or {}
    snapshots = slots.get("snapshots") or []
    emit_field_details = len(snapshots) <= 25
    seen = set()
    for index, snapshot in enumerate(snapshots):
        if not isinstance(snapshot, dict):
            continue
        identity = snapshot.get("snapshot_id") or snapshot.get("content_hash") or f"input-slot-{index}"
        if identity in seen:
            continue
        seen.add(identity)
        attrs = {"snapshot_id": snapshot.get("snapshot_id"), "snapshot_hash": snapshot.get("content_hash"),
                 "dimension": snapshot.get("dimension"), "symbol": snapshot.get("symbol"),
                 "manifest_id": manifest.get("manifest_id") or manifest.get("id"),
                 "availability": snapshot.get("availability_status"), "quality": snapshot.get("quality_status"),
                 "usage": "report_input", "origin": snapshot.get("origin", "unknown")}
        telemetry_event("report.input", attributes=attrs)
        if emit_field_details:
            raw_facts = snapshot.get("facts") or {}
            compact_facts = (
                {
                    k: v
                    for k, v in raw_facts.items()
                    if k not in {"_uzi_top_level_fields", "_market_data_audit"}
                }
                if isinstance(raw_facts, dict)
                else {}
            )
            observe_data_fields(
                payload=compact_facts,
                field_sources=snapshot.get("field_sources") or {},
                attributes=attrs,
                evidence=snapshot.get("source_refs") or [],
            )
    telemetry_event("report.inputs", attributes={"snapshot_count": len(seen),
                    "manifest_id": manifest.get("manifest_id") or manifest.get("id")})
    for stock in (manifest.get("input_preflight") or {}).get("stocks", []):
        for category in ("data_issues", "evidence_gaps", "input_blockers"):
            for gap in stock.get(category) or []:
                if isinstance(gap, dict):
                    telemetry_event("report.input_gap", attributes={"symbol": stock.get("symbol"),
                        "dimension": gap.get("dimension") or gap.get("dim") or gap.get("dimension_id"),
                        "field_path": gap.get("field") or gap.get("field_path"),
                        "gap_reason": gap.get("reason_code") or gap.get("code"),
                        "gap_basis": category, "data_missing": True})
    aggregate = _USAGE.get()
    if aggregate is not None:
        aggregate["input_snapshot_count"] = len(seen)


def observe_report_gaps(symbol: str, gaps: dict) -> None:
    if not telemetry_enabled():
        return
    rows = [row for row in gaps.get("tasks", []) if isinstance(row, dict)]
    for row in rows:
        telemetry_event("report.gap", attributes={"symbol": symbol, "dimension": row.get("dim"),
            "field_path": row.get("field"), "gap_status": row.get("status", "unknown"),
            "gap_reason": row.get("reason_code"), "severity": row.get("severity"),
            "gap_basis": "report_disclosure"})
    aggregate = _USAGE.get()
    if aggregate is not None:
        with aggregate["lock"]:
            aggregate["reported_gap_count"] += len(rows)


__all__ = [
    "append_canonical_event",
    "configure_telemetry",
    "observe_data_fields",
    "record_codex_usage",
    "record_runtime_failure",
    "report_telemetry",
    "safe_source_url",
    "shutdown_telemetry",
    "telemetry_enabled",
    "telemetry_event",
    "telemetry_span",
    "trace_collection",
]
