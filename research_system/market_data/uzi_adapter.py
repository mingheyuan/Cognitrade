from __future__ import annotations

from collections.abc import Mapping, Sequence
from copy import deepcopy
from dataclasses import dataclass
from datetime import UTC, date, datetime
from typing import Any, cast
from zoneinfo import ZoneInfo

from research_system.common.failures import record_runtime_failure
from research_system.common.records import parse_record, parse_values
from research_system.market_data.contracts import (
    EvidenceGrade,
    EvidenceInput,
    SnapshotIngestInput,
    SnapshotStatus,
    canonical_hash,
    cutoff_at_for_date,
)
from research_system.market_data.dimension_contracts import (
    DEFAULT_DIMENSION_REGISTRY,
    DimensionContract,
    DimensionRegistry,
)
from research_system.market_data.native_field_contracts import native_empty_value
from research_system.market_data.native_projection import EMPTY_INPUT_VERSION
from research_system.market_data.uzi_snapshot_evidence import SnapshotEvidence
from research_system.market_data.uzi_snapshot_history import (
    historical_query_manifest,
    live_query_manifest,
    parse_source_trace,
)
from research_system.market_data.uzi_snapshot_payload import SnapshotPayload

_PROVIDER_FAILURES = frozenset(
    {
        "error",
        "failed",
        "provider_unavailable",
        "rate_limited",
        "parse_failed",
        "timeout",
        "assumption_only",
    }
)
_HOST_GAPS = {"data_gap", "no_data", "missing_result"}
_NATIVE_UNAVAILABLE_STATUSES = _PROVIDER_FAILURES | _HOST_GAPS | {"missing"}


def _provider_failure_errors(trace: Sequence[Mapping[str, object]]) -> list[str]:
    """Project sanitized source-attempt failures into task diagnostics."""

    errors: list[str] = []
    for row in trace:
        status = str(row.get("status") or "").strip().lower()
        if status in {"available", "success", "succeeded", "skipped"}:
            continue
        provider = str(row.get("provider_id") or row.get("source_id") or "unknown_provider").strip()
        error_type = str(row.get("error_type") or status or "Unavailable").strip()
        errors.append(f"provider {provider}: {status or 'unavailable'} ({error_type})")
    return errors


@dataclass(frozen=True)
class _Quality:
    status: str
    available: bool
    envelope_error: bool

    @classmethod
    def from_provider(
        cls,
        snapshot: Mapping[str, object],
        facts: Mapping[str, object],
        quality: Mapping[str, object] | None,
        has_data: bool,
    ) -> _Quality:
        status = (
            str(snapshot.get("quality_status") or snapshot.get("status") or facts.get("availability") or "data_gap")
            .strip()
            .lower()
        )
        failed = False
        if quality is not None:
            envelope = facts.get("_uzi_raw_result")
            native = envelope if isinstance(envelope, Mapping) else {}
            value = native.get("_pipeline")
            pipeline = value if isinstance(value, Mapping) else {}
            pipeline_quality = str(pipeline.get("quality") or "").lower()
            failed = bool(
                pipeline_quality == "error"
                or (pipeline.get("error") and not pipeline.get("quality"))
                or native.get("error")
                or native.get("_timeout")
            )
            if failed:
                status = "error"
            elif status not in _PROVIDER_FAILURES and (
                has_data or pipeline_quality in {"full", "partial", "missing"} or status not in _HOST_GAPS
            ):
                # Cached gaps may reflect older host requirements on counts and prices.
                status = cast(str, quality["quality"])
        available = (quality is not None or has_data) and status not in _NATIVE_UNAVAILABLE_STATUSES
        return cls(status, available, failed)

    def validation(self, errors: list[str], pit_safe: bool) -> dict[str, object]:
        return {
            "adapter": "cognitrade_uzi_native_gate_v1",
            "semantic_errors": errors,
            "native_available": self.available,
            "native_quality_status": self.status,
            "native_gate_passed": self.available,
            "pit_safe": pit_safe,
            "audit_passed": not errors and pit_safe,
            "audit_errors": errors,
        }


def _reconstruction_from_provider(value: object, as_of: date) -> dict[str, object] | None:
    if isinstance(value, Mapping):
        record = dict(value)
        if record.get("safe") is True and record.get("requested_as_of_date") == as_of.isoformat():
            return record
    return None


def _apply_price_from_provider(raw: dict[str, object], evidence: Mapping[str, Any]) -> None:
    # Independent replay evidence belongs in raw. Native QFQ indicators retain the original inputs.
    for field in ("corporate_actions", "adjustment_factors"):
        if field in evidence:
            raw[field] = deepcopy(evidence[field])
    base = cast(Mapping[str, object] | None, raw.get("field_queries"))
    raw["field_queries"] = {
        **parse_record(base),
        **deepcopy(parse_record(evidence.get("field_queries"))),
    }


def _price_receipt(
    price: Mapping[str, object],
    available: bool,
    native: bool,
) -> dict[str, object]:
    receipt: dict[str, object] = {
        "price_evidence": {
            key: deepcopy(price.get(key))
            for key in ("provider_version", "observed_at", "status", "retryable", "error_reason", "field_sources")
        }
    }
    if price.get("status") != "available" and available and not native:
        receipt["collection_outcome"] = "partial"
        receipt["partial_disclosure"] = {
            "excluded_from_scoring": False,
            "reason_code": "price_evidence_unavailable",
            "retryable": bool(price.get("retryable")),
            "message": "UZI 行情可用于报告，但回放所需公司行动/因子证明未完成："
            + str(price.get("error_reason") or "source query unavailable"),
        }
    return receipt


@dataclass(frozen=True)
class _Observation:
    as_of: date
    local_day: date
    cutoff: datetime
    reconstruction: dict[str, object] | None
    proof: SnapshotEvidence

    @property
    def published_at(self) -> datetime:
        return self.cutoff if self.reconstruction is not None else self.proof.observed_at

    def validate(
        self,
        raw: Mapping[str, object],
        errors: list[str],
        source_trace: Sequence[Mapping[str, object]],
    ) -> tuple[list[EvidenceInput], list[str]]:
        if not self.proof.pit_safe:
            errors.append(
                "native UZI fetcher has no historical as_of contract; current observation cannot reconstruct this date"
            )
        evidence, evidence_errors = self.proof.project(
            raw,
            cutoff_at=self.cutoff,
            reconstruction=self.reconstruction,
        )
        errors.extend(evidence_errors)
        if not raw:
            errors.extend(_provider_failure_errors(source_trace))
        return evidence, list(dict.fromkeys(errors))

    def manifest_from_provider(
        self,
        snapshot: Mapping[str, Any],
        contract: DimensionContract,
        fields: _ProviderInput,
        projection: SnapshotPayload,
        quality: _Quality,
        source_trace: list[dict[str, object]],
    ) -> tuple[dict[str, object], SnapshotStatus]:
        dimension = contract.dimension
        provider = self.proof.provider_id
        manifest: dict[str, object] = {
            "requested_as_of_date": self.as_of.isoformat(),
            "observed_local_date": self.local_day.isoformat(),
            "pit_safe": self.proof.pit_safe,
            "pit_mode": "historical_reconstruction" if self.reconstruction is not None else "live_observation",
            "snapshot_type": contract.snapshot_type,
            "provider": provider,
            "native_quality_status": quality.status,
            "degrade_reasons": parse_values(snapshot.get("degrade_reasons")),
            "missing_fields": parse_values(snapshot.get("missing_fields")),
            "field_coverage": parse_record(snapshot.get("field_coverage")),
            "source_trace": source_trace,
        }
        if projection.native_quality is not None:
            manifest["native_field_contract"] = projection.native_quality
        if dimension == "2_kline":
            adjustment = (
                "unadjusted"
                if projection.unadjusted
                else str(fields.raw.get("ohlcv_adjustment") or "").strip().lower()
            )
            if adjustment:
                manifest["coverage"] = {"ohlcv_adjustment": adjustment}
        status = SnapshotStatus.AVAILABLE if quality.available else SnapshotStatus.DATA_GAP
        if self.reconstruction is not None:
            historical, status = historical_query_manifest(
                dimension=dimension,
                provider=provider,
                as_of_date=self.as_of,
                reconstruction=self.reconstruction,
                payload=projection.fields,
                raw=fields.raw,
                facts=fields.facts,
                source_trace=source_trace,
                declared_status=quality.status,
                field_quality=projection.native_quality,
                envelope_error=quality.envelope_error,
            )
            manifest.update(historical)
        elif self.proof.pit_safe:
            manifest.update(
                live_query_manifest(
                    contract=contract,
                    provider=provider,
                    as_of_date=self.as_of,
                    payload=projection.fields,
                    raw=fields.raw,
                    field_sources=snapshot.get("field_sources"),
                )
            )
        if fields.price is not None:
            manifest.update(_price_receipt(fields.price, quality.available, projection.native_quality is not None))
        return manifest, status

    def preserve_transport(
        self,
        facts: Mapping[str, object],
        payload: dict[str, object],
        query_manifest: dict[str, object],
        evidence: list[EvidenceInput],
        status: SnapshotStatus,
    ) -> dict[str, object]:
        observed_at = self.proof.observed_at
        cutoff_at = self.cutoff
        provider_id = self.proof.provider_id
        # Reconstruction of one dimension cannot date the current symbol-level bonus.
        transport = {
            key: deepcopy(dict(value))
            for key in ("_uzi_root_fields", "_uzi_top_level_fields")
            if isinstance(value := facts.get(key), Mapping)
        }
        if transport:
            payload.update(transport)
            digest = canonical_hash(transport)
            captured_before_cutoff = observed_at <= cutoff_at
            query_manifest["native_symbol_transport"] = {
                "version": "native-symbol-transport-v1",
                "content_hash": digest,
                "observed_at": observed_at.isoformat(),
                "bonus_status": "fixed_observation" if captured_before_cutoff else "not_fixed_historical",
                "reason": "captured_before_cutoff"
                if captured_before_cutoff
                else "dimension_reconstruction_does_not_prove_symbol_bonus",
            }
            if captured_before_cutoff:
                evidence.append(
                    EvidenceInput(
                        provider=provider_id,
                        source_kind="native_symbol_transport",
                        # The immutable payload already stores the complete
                        # transport. Large native fund/NAV lists exceed the inline
                        # evidence column's 256 KiB bound; commit their exact hash
                        # without duplicating or truncating those source bytes.
                        content_hash=digest,
                        published_at=observed_at,
                        observed_at=observed_at,
                        grade=EvidenceGrade.A,
                        immutable_proof=True,
                        metadata={
                            "transport_version": "native-symbol-transport-v1",
                            "purpose": "native_input_transport",
                            "content_storage": "immutable_snapshot_payload",
                        },
                    )
                )
        if status == SnapshotStatus.VERIFIED_EMPTY:
            # Keep actual zero counts, empty lists and source/error envelope.
            # The collection status is not a native fact or a replacement for
            # these bytes. Store them outside the strict empty payload, bound
            # by the immutable snapshot hash and an explicit transport hash.
            native_input = {
                key: deepcopy(payload[key])
                for key in (
                    "raw",
                    "_uzi_raw_result",
                    "_uzi_root_fields",
                    "_uzi_top_level_fields",
                )
                if key in payload
            }
            query_manifest["native_empty_input"] = {
                "version": EMPTY_INPUT_VERSION,
                "payload": native_input,
                "content_hash": canonical_hash(native_input),
            }
            payload = {}
        return payload


def _record_timing(
    snapshot: Mapping[str, object],
    facts: Mapping[str, object],
    query_manifest: dict[str, object],
) -> None:
    recovery_receipt = snapshot.get("historical_recovery_receipt")
    if isinstance(recovery_receipt, Mapping):
        query_manifest["historical_recovery_receipt"] = deepcopy(dict(recovery_receipt))
    envelope = facts.get("_uzi_raw_result")
    wave_timing = (
        snapshot.get("wave_timing")
        or facts.get("_wave_timing")
        or (envelope.get("_wave_timing") if isinstance(envelope, Mapping) else None)
    )
    if isinstance(wave_timing, Mapping):
        query_manifest["wave_timing"] = deepcopy(dict(wave_timing))


def _disclosure_evidence(
    symbol: str,
    dimension: str,
    as_of_date: date,
    reason_code: str,
    provider: str,
    observed_at: datetime,
) -> EvidenceInput:
    return EvidenceInput(
        provider=provider,
        source_kind="availability_disclosure",
        content_hash=canonical_hash(
            {
                "symbol": symbol,
                "dimension": dimension,
                "as_of_date": as_of_date,
                "reason_code": reason_code,
            }
        ),
        published_at=observed_at,
        observed_at=observed_at,
        grade=EvidenceGrade.C,
        immutable_proof=False,
        metadata={"reason_code": reason_code, "excluded_from_scoring": True},
    )


_ABSENT = object()
_NATIVE_PREFIX = "_uzi_raw_result.data."


def _field_value(value: object, path: str) -> object:
    part, _, rest = path.partition(".")
    if isinstance(value, (list, tuple)):
        if part == "*":
            return [_field_value(item, rest) if rest else item for item in value]
        if not part.isdigit() or int(part) >= len(value):
            return _ABSENT
        child = value[int(part)]
    elif isinstance(value, Mapping) and part in value:
        child = value[part]
    else:
        return _ABSENT
    return _field_value(child, rest) if rest else child


def _bind_native_sources(
    sources: dict[str, object],
    declared: Mapping[str, object],
    raw: Mapping[str, object],
    envelope: Mapping[str, object],
    native: Mapping[str, object],
) -> None:
    # Native envelope lineage is more specific than the recovered-fact map.
    metadata = envelope.get("field_sources")
    native_sources = dict(metadata) if isinstance(metadata, Mapping) else {}
    native_sources.update(
        {
            path[len(_NATIVE_PREFIX) :]: source
            for path, source in declared.items()
            if path.startswith(_NATIVE_PREFIX)
        }
    )
    for path, source in native_sources.items():
        native_path = _NATIVE_PREFIX + path
        if path == "$":
            sources.setdefault(_NATIVE_PREFIX.rstrip("."), deepcopy(source))
            continue
        if native_path not in declared:
            sources[native_path] = deepcopy(source)
        native_value = _field_value(native, path)
        if (
            native_value is not _ABSENT
            and _field_value(raw, path) == native_value
            and "raw." + path not in declared
        ):
            sources["raw." + path] = deepcopy(source)


@dataclass(frozen=True)
class _ProviderInput:
    facts: dict[str, object]
    raw: dict[str, object]
    has_data: bool
    price: Mapping[str, object] | None


class UziSnapshotAdapter:
    """Persist one live UZI result while preserving UZI's native quality gate.

    Point-in-time, evidence and normalized-shape checks are retained as audit
    metadata.  They must not turn a UZI ``full``/``partial`` result into a hard
    report failure because upstream itself does not use those extra contracts.
    """

    def __init__(self, *, registry: DimensionRegistry = DEFAULT_DIMENSION_REGISTRY) -> None:
        self.registry = registry
        self._dimension_by_snapshot_type = {contract.snapshot_type: contract.dimension for contract in registry}

    def dimension_for_snapshot_type(self, snapshot_type: str) -> str:
        try:
            return self._dimension_by_snapshot_type[str(snapshot_type or "").strip()]
        except KeyError as exc:
            raise ValueError(f"unsupported UZI snapshot type: {snapshot_type}") from exc

    def adapt(
        self,
        snapshot: Mapping[str, Any],
        *,
        symbol: str,
        market: str,
        exchange_timezone: str,
        as_of_date: date,
        collection_task_id: str | None = None,
        provider_attempt_id: str | None = None,
    ) -> SnapshotIngestInput:
        snapshot_type = str(snapshot.get("snapshot_type") or "").strip()
        dimension = self.dimension_for_snapshot_type(snapshot_type)
        fields = self._parse_provider_fields(dimension, snapshot.get("facts"))
        observed_at = self._timestamp(snapshot.get("retrieved_at"))
        local_day = observed_at.astimezone(ZoneInfo(exchange_timezone)).date()
        reconstruction = _reconstruction_from_provider(snapshot.get("historical_reconstruction"), as_of_date)
        contract = self.registry.get(dimension)
        projection = SnapshotPayload.from_provider(
            contract, fields.raw, facts=fields.facts, symbol=symbol, market=market, observed_at=observed_at
        )
        quality = _Quality.from_provider(snapshot, fields.facts, projection.native_quality, fields.has_data)
        proof = SnapshotEvidence.from_provider(
            snapshot.get("source"),
            dimension=dimension,
            observed_at=observed_at,
            exchange_timezone=exchange_timezone,
            pit_safe=as_of_date == local_day or reconstruction is not None,
        )
        observation = _Observation(
            as_of_date, local_day, cutoff_at_for_date(as_of_date, exchange_timezone), reconstruction, proof
        )
        trace = parse_source_trace(snapshot)
        evidence, errors = observation.validate(fields.raw, projection.errors, trace)
        manifest, status = observation.manifest_from_provider(
            snapshot, contract, fields, projection, quality, trace
        )
        payload = observation.preserve_transport(fields.facts, projection.fields, manifest, evidence, status)
        _record_timing(snapshot, fields.facts, manifest)
        return SnapshotIngestInput(
            symbol=symbol,
            market=market,
            exchange_timezone=exchange_timezone,
            dimension=dimension,
            contract_version=self.registry.contract_version,
            as_of_date=as_of_date,
            status=status,
            payload=payload,
            effective_at=observation.published_at,
            published_at=observation.published_at,
            observed_at=observed_at,
            ingested_at=datetime.now(UTC),
            source_version="uzi-3.9.4-b3665e8",
            source_priority=int(proof.source.get("chain_position") or 0) + 10,
            origin="provider",
            query_manifest=manifest,
            validation=quality.validation(errors, proof.pit_safe),
            field_sources=self._field_source_projection(
                snapshot=snapshot,
                facts=fields.facts,
                raw=fields.raw,
                provider_id=proof.provider_id,
                price_evidence=fields.price,
            ),
            evidence=evidence,
            observation_metadata={
                "native_snapshot_date": snapshot.get("snapshot_date"),
                "native_fallback_applied": bool(snapshot.get("fallback_applied")),
                "collection_outcome": manifest.get("collection_outcome"),
            },
            collection_task_id=collection_task_id,
            provider_attempt_id=provider_attempt_id,
        )

    def _parse_provider_fields(self, dimension: str, value: object) -> _ProviderInput:
        facts = dict(value) if isinstance(value, Mapping) else {}
        if dimension == "11_governance":
            from research_system.adapters.vendors.controller_pledge import (
                sanitize_governance_pledge,
            )

            # Old archive envelopes may contain company-wide statistics while
            # recovery facts hold a verified controller observation. Sanitize
            # each before normal precedence handling, leaving original source
            # bytes intact in the retained audit envelope.
            raw_facts = sanitize_governance_pledge(facts)
            envelope = facts.get("_uzi_raw_result")
            if isinstance(envelope, Mapping) and isinstance(envelope.get("data"), Mapping):
                envelope_data = sanitize_governance_pledge(dict(envelope["data"]))
                controller_fields = {
                    "pledge",
                    "pledges",
                    "actual_controller",
                    "controller",
                    "controller_pledge_coverage",
                }
                if envelope_data.get("pledge"):
                    for field in controller_fields:
                        raw_facts.pop(field, None)
                elif raw_facts.get("pledge"):
                    for field in controller_fields:
                        envelope_data.pop(field, None)
                raw_facts["_uzi_raw_result"] = {
                    **envelope,
                    "data": envelope_data,
                }
            raw = sanitize_governance_pledge(self._raw_data(raw_facts))
        else:
            raw = self._raw_data(facts)
        has_data = any(key != "price_evidence" for key in raw)
        price = facts.get("price_evidence")
        price_evidence = price if dimension == "2_kline" and isinstance(price, Mapping) else None
        if price_evidence is not None:
            _apply_price_from_provider(raw, price_evidence)
        return _ProviderInput(facts, raw, has_data, price_evidence)

    def disclosed_gap(
        self,
        *,
        symbol: str,
        market: str,
        exchange_timezone: str,
        dimension: str,
        as_of_date: date,
        reason_code: str,
        message: str,
        collection_task_id: str | None = None,
        provider_attempt_id: str | None = None,
        attempted_reconstruction: bool = False,
    ) -> SnapshotIngestInput:
        """Persist a safe, scoring-excluded terminal disclosure.

        The record states that data is unavailable; it never substitutes a
        current value for the requested historical date.
        """

        observed_at = datetime.now(UTC)
        provider = f"cognitrade.historical.{dimension}"
        payload = {
            "availability": "historically_unavailable",
            "reason_code": reason_code,
            "message": message,
            "excluded_from_scoring": True,
        }
        return SnapshotIngestInput(
            symbol=symbol,
            market=market,
            exchange_timezone=exchange_timezone,
            dimension=dimension,
            contract_version=self.registry.contract_version,
            as_of_date=as_of_date,
            status=SnapshotStatus.DATA_GAP,
            payload=payload,
            effective_at=cutoff_at_for_date(as_of_date, exchange_timezone),
            published_at=observed_at,
            observed_at=observed_at,
            ingested_at=observed_at,
            source_version="cognitrade-historical-disclosure-v1",
            source_priority=10_000,
            origin="derived",
            query_manifest={
                "requested_as_of_date": as_of_date.isoformat(),
                "native_quality_status": "data_gap",
                "pit_safe": True,
                "pit_mode": "historical_unavailable_disclosure",
                "snapshot_type": self.registry.get(dimension).snapshot_type,
                "provider": provider,
                "degradation": {
                    "safe_for_report": True,
                    "excluded_from_scoring": True,
                    "reason_code": reason_code,
                    "message": message,
                    "attempted_reconstruction": attempted_reconstruction,
                },
            },
            validation={
                "adapter": "cognitrade_historical_disclosure_v1",
                "semantic_errors": [message],
                "native_available": False,
                "pit_safe": True,
            },
            field_sources={"$": provider},
            evidence=[_disclosure_evidence(symbol, dimension, as_of_date, reason_code, provider, observed_at)],
            observation_metadata={"disclosure_only": True},
            collection_task_id=collection_task_id,
            provider_attempt_id=provider_attempt_id,
        )

    @staticmethod
    def _field_source_projection(
        *,
        snapshot: Mapping[str, Any],
        facts: dict[str, object],
        raw: dict[str, object],
        provider_id: str,
        price_evidence: object = None,
    ) -> dict[str, object]:
        """Retain field lineage when the facts acquire persisted payload scopes.

        A native value and a recovered fact can share a name but have different
        providers. Only bind a copied value to another scope when its value is
        unchanged; explicit scoped bindings always win over generated aliases.
        """
        declared = snapshot.get("field_sources")
        declared = deepcopy(dict(declared)) if isinstance(declared, Mapping) else {}
        sources = {"$": provider_id, **declared}
        envelope = facts.get("_uzi_raw_result")
        envelope = envelope if isinstance(envelope, Mapping) else {}
        native = envelope.get("data")
        native = native if isinstance(native, Mapping) else {}
        for path, source in declared.items():
            if path == "$" or path.startswith(("raw.", "_uzi_")):
                continue
            raw_value, fact_value = _field_value(raw, path), _field_value(facts, path)
            if raw_value is not _ABSENT and (fact_value is _ABSENT or fact_value == raw_value):
                sources.setdefault("raw." + path, deepcopy(source))
            native_value = _field_value(native, path)
            if native_value is not _ABSENT and (fact_value is _ABSENT or fact_value == native_value):
                sources.setdefault(_NATIVE_PREFIX + path, deepcopy(source))

        _bind_native_sources(sources, declared, raw, envelope, native)

        if isinstance(price_evidence, Mapping):
            evidence_sources = price_evidence.get("field_sources")
            if isinstance(evidence_sources, Mapping):
                for path, source in evidence_sources.items():
                    # Independent replay facts replace the normalized copies,
                    # while the retained native envelope stays immutable.
                    sources[path] = deepcopy(source)
                    if path != "$" and _field_value(raw, path) is not _ABSENT:
                        sources["raw." + path] = deepcopy(source)
        return sources

    @staticmethod
    def _raw_data(facts: dict[str, object]) -> dict[str, object]:
        envelope = facts.get("_uzi_raw_result")
        if isinstance(envelope, Mapping) and isinstance(envelope.get("data"), Mapping):
            raw = dict(envelope["data"])
        else:
            raw = {
                key: value for key, value in facts.items() if not str(key).startswith("_") and key != "availability"
            }
        # Provider recovery deliberately preserves the immutable UZI envelope
        # and writes recovered observations beside it in ``facts``.  Merge
        # only missing/empty public fields here; otherwise the strict adapter
        # would keep validating the failed native value and silently ignore a
        # successful eFinance/BaoStock/direct-HTTP fallback.
        metadata_fields = {"availability", "data_gap", "message"}
        for field, value in facts.items():
            if str(field).startswith("_") or field in metadata_fields:
                continue
            if native_empty_value(raw.get(field)):
                raw[field] = value
        return raw

    @staticmethod
    def _timestamp(value: object) -> datetime:
        if isinstance(value, datetime):
            resolved = value
        else:
            # A date-only Z suffix is handled by the legacy host timestamp convention.
            try:
                text = str(value or "").replace("Z", "+00:00")
                resolved = datetime.fromisoformat(text)
            except ValueError as exc:
                # Preserve the collection clock used for missing or malformed retrieval times.
                record_runtime_failure("snapshot.retrieved_at", exc)
                resolved = datetime.now(UTC)
        if resolved.tzinfo is None:
            resolved = resolved.replace(tzinfo=UTC)
        return resolved.astimezone(UTC)

    def _normalize_payload(
        self,
        dimension: str,
        raw: dict[str, object],
        *,
        facts: dict[str, object],
        snapshot: dict[str, object],
        symbol: str,
        market: str,
        observed_at: datetime,
    ) -> tuple[dict[str, object], list[str]]:
        projection = SnapshotPayload.from_provider(
            self.registry.get(dimension),
            raw,
            facts=facts,
            symbol=symbol,
            market=market,
            observed_at=observed_at,
        )
        return projection.fields, projection.errors


__all__ = ["UziSnapshotAdapter"]
