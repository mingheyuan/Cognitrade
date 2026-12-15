from __future__ import annotations

from collections.abc import Mapping, Sequence
from copy import deepcopy
from datetime import date, datetime, timezone
from typing import Any, cast
from zoneinfo import ZoneInfo

from research_system.common.numbers import first_yi_float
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
    DimensionRegistry,
)
from research_system.market_data.native_field_contracts import (
    native_empty_value,
    native_field_quality,
)
from research_system.market_data.native_projection import EMPTY_INPUT_VERSION
from research_system.market_data.uzi_snapshot_evidence import SnapshotEvidence
from research_system.market_data.uzi_snapshot_history import (
    historical_query_manifest,
    live_query_manifest,
    parse_source_trace,
)

_NATIVE_UNAVAILABLE_STATUSES = frozenset(
    {
        "assumption_only",
        "data_gap",
        "failed",
        "missing_result",
        "missing",
        "error",
        "no_data",
        "parse_failed",
        "provider_unavailable",
        "rate_limited",
        "timeout",
    }
)


def _native_envelope_error(snapshot: Mapping[str, Any]) -> bool:
    facts = snapshot.get("facts")
    envelope = facts.get("_uzi_raw_result") if isinstance(facts, Mapping) else None
    pipeline = envelope.get("_pipeline") if isinstance(envelope, Mapping) else None
    if isinstance(pipeline, Mapping):
        if str(pipeline.get("quality") or "").lower() == "error":
            return True
        if pipeline.get("error") and not pipeline.get("quality"):
            return True
    return bool(isinstance(envelope, Mapping) and (envelope.get("error") or envelope.get("_timeout")))


class UziSnapshotAdapter:
    """Persist one live UZI result while preserving UZI's native quality gate.

    Point-in-time, evidence and normalized-shape checks are retained as audit
    metadata.  They must not turn a UZI ``full``/``partial`` result into a hard
    report failure because upstream itself does not use those extra contracts.
    """

    def __init__(
        self, *, registry: DimensionRegistry = DEFAULT_DIMENSION_REGISTRY
    ) -> None:
        self.registry = registry
        self._dimension_by_snapshot_type = {
            contract.snapshot_type: contract.dimension for contract in registry
        }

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
        facts = (
            dict(snapshot.get("facts") or {})
            if isinstance(snapshot.get("facts"), Mapping)
            else {}
        )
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
                controller_fields = {"pledge", "pledges", "actual_controller", "controller", "controller_pledge_coverage"}
                if envelope_data.get("pledge"):
                    for field in controller_fields:
                        raw_facts.pop(field, None)
                elif raw_facts.get("pledge"):
                    for field in controller_fields:
                        envelope_data.pop(field, None)
                raw_facts["_uzi_raw_result"] = {
                    **envelope, "data": envelope_data,
                }
            raw = sanitize_governance_pledge(self._raw_data(raw_facts))
        else:
            raw = self._raw_data(facts)
        native_data_present = bool({key: value for key, value in raw.items() if key != "price_evidence"})
        price_evidence = facts.get("price_evidence")
        if dimension == "2_kline" and isinstance(price_evidence, Mapping):
            # Add independent replay facts to the normalized copy, never alter
            # the pinned native envelope or its qfq technical indicators.
            for field in ("corporate_actions", "adjustment_factors"):
                if field in price_evidence:
                    raw[field] = deepcopy(price_evidence[field])
            raw["field_queries"] = {
                **dict(raw.get("field_queries") or {}),
                **deepcopy(dict(price_evidence.get("field_queries") or {})),
            }
        observed_at = self._timestamp(snapshot.get("retrieved_at"))
        local_observed_date = observed_at.astimezone(ZoneInfo(exchange_timezone)).date()
        reconstruction = (
            dict(snapshot.get("historical_reconstruction") or {})
            if isinstance(snapshot.get("historical_reconstruction"), Mapping)
            else {}
        )
        reconstruction_safe = bool(
            reconstruction.get("safe") is True
            and reconstruction.get("requested_as_of_date") == as_of_date.isoformat()
        )
        payload, semantic_errors = self._normalize_payload(
            dimension,
            raw,
            facts=facts,
            snapshot=dict(snapshot),
            symbol=symbol,
            market=market,
            observed_at=observed_at,
        )
        declared_status = (
            str(
                snapshot.get("quality_status")
                or snapshot.get("status")
                or facts.get("availability")
                or "data_gap"
            )
            .strip()
            .lower()
        )
        contract = self.registry.get(dimension)
        native_contract = contract.field_contract_basis == "native_uzi"
        field_quality = native_field_quality(dimension, {"raw": raw}) if native_contract else None
        envelope_error = native_contract and _native_envelope_error(snapshot)
        if field_quality is not None:
            envelope = facts.get("_uzi_raw_result")
            pipeline = envelope.get("_pipeline") if isinstance(envelope, Mapping) else None
            pipeline_quality = str(pipeline.get("quality") or "").lower() if isinstance(pipeline, Mapping) else ""
            if envelope_error:
                declared_status = "error"
            elif declared_status not in {"error", "failed", "provider_unavailable", "rate_limited", "parse_failed", "timeout", "assumption_only"} and (
                native_data_present or pipeline_quality in {"full", "partial", "missing"}
                or declared_status not in {"data_gap", "no_data", "missing_result"}
            ):
                # A cached host data_gap label may have come from the removed
                # positive-price/cardinality/normalized-field requirements.
                declared_status = cast(str, field_quality["quality"])
        # UZI's ``degraded``/``partial`` describe acquisition quality, not the
        # strict PIT contract.  Preserve raw results as availability candidates
        # and let normalized fields, evidence, and ingestion validation decide;
        # only explicit provider failures are rejected up front.
        native_available = (
            (native_contract or native_data_present)
            and declared_status not in _NATIVE_UNAVAILABLE_STATUSES
        )
        pit_safe = as_of_date == local_observed_date or reconstruction_safe
        if not pit_safe:
            semantic_errors.append(
                "native UZI fetcher has no historical as_of contract; current observation cannot reconstruct this date"
            )
        proof = SnapshotEvidence.from_provider(
            snapshot.get("source"), dimension=dimension, observed_at=observed_at,
            exchange_timezone=exchange_timezone, pit_safe=pit_safe,
        )
        cutoff_at = cutoff_at_for_date(as_of_date, exchange_timezone)
        evidence, evidence_errors = proof.project(
            raw, cutoff_at=cutoff_at, reconstruction=reconstruction if reconstruction_safe else None,
        )
        semantic_errors.extend(evidence_errors)
        source_trace = parse_source_trace(snapshot)
        if not raw:
            semantic_errors.extend(self._provider_failure_errors(source_trace))
        semantic_errors = list(dict.fromkeys(semantic_errors))
        status = (
            SnapshotStatus.AVAILABLE if native_available else SnapshotStatus.DATA_GAP
        )
        provider_id = proof.provider_id
        published_at = cutoff_at if reconstruction_safe else observed_at
        pit_mode = (
            "historical_reconstruction" if reconstruction_safe else "live_observation"
        )
        query_manifest: dict[str, object] = {
            "requested_as_of_date": as_of_date.isoformat(),
            "observed_local_date": local_observed_date.isoformat(),
            "pit_safe": pit_safe,
            "pit_mode": pit_mode,
            "snapshot_type": snapshot_type,
            "provider": provider_id,
            "native_quality_status": declared_status,
            "degrade_reasons": list(snapshot.get("degrade_reasons") or []),
            "missing_fields": list(snapshot.get("missing_fields") or []),
            "field_coverage": dict(snapshot.get("field_coverage") or {}),
            "source_trace": source_trace,
        }
        if field_quality is not None:
            query_manifest["native_field_contract"] = field_quality
        if dimension == "2_kline":
            unadjusted_ohlcv = self._unadjusted_kline_ohlcv(facts, raw)
            adjustment = (
                "unadjusted"
                if unadjusted_ohlcv
                else str(raw.get("ohlcv_adjustment") or "").strip().lower()
            )
            if adjustment:
                query_manifest["coverage"] = {"ohlcv_adjustment": adjustment}
        if reconstruction_safe:
            historical, status = historical_query_manifest(
                dimension=dimension, provider=provider_id, as_of_date=as_of_date,
                reconstruction=reconstruction, payload=payload, raw=raw, facts=facts,
                source_trace=source_trace, declared_status=declared_status,
                field_quality=field_quality, envelope_error=envelope_error,
            )
            query_manifest.update(historical)
        elif pit_safe:
            query_manifest.update(live_query_manifest(
                contract=contract, provider=provider_id, as_of_date=as_of_date,
                payload=payload, raw=raw, field_sources=snapshot.get("field_sources"),
            ))
        if dimension == "2_kline" and isinstance(price_evidence, Mapping):
            query_manifest["price_evidence"] = {
                key: deepcopy(price_evidence.get(key))
                for key in ("provider_version", "observed_at", "status", "retryable", "error_reason", "field_sources")
            }
            if price_evidence.get("status") != "available" and native_available and not native_contract:
                query_manifest["collection_outcome"] = "partial"
                query_manifest["partial_disclosure"] = {
                    "excluded_from_scoring": False,
                    "reason_code": "price_evidence_unavailable",
                    "retryable": bool(price_evidence.get("retryable")),
                    "message": "UZI 行情可用于报告，但回放所需公司行动/因子证明未完成：" + str(price_evidence.get("error_reason") or "source query unavailable"),
                }
        # A native symbol has lane-specific roots and optional bonus fields.
        # Preserve their presence states outside DimResult.data. Historical
        # dimension reconstruction alone does not prove a current root spill.
        transport = {
            key: deepcopy(dict(facts[key]))
            for key in ("_uzi_root_fields", "_uzi_top_level_fields")
            if isinstance(facts.get(key), Mapping)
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
                "reason": "captured_before_cutoff" if captured_before_cutoff else "dimension_reconstruction_does_not_prove_symbol_bonus",
            }
            if captured_before_cutoff:
                evidence.append(EvidenceInput(
                    provider=provider_id, source_kind="native_symbol_transport",
                    # The immutable payload already stores the complete
                    # transport. Large native fund/NAV lists exceed the inline
                    # evidence column's 256 KiB bound; commit their exact hash
                    # without duplicating or truncating those source bytes.
                    content_hash=digest,
                    published_at=observed_at, observed_at=observed_at,
                    grade=EvidenceGrade.A, immutable_proof=True,
                    metadata={"transport_version": "native-symbol-transport-v1", "purpose": "native_input_transport", "content_storage": "immutable_snapshot_payload"},
                ))
        if status == SnapshotStatus.VERIFIED_EMPTY:
            # Keep actual zero counts, empty lists and source/error envelope.
            # The collection status is not a native fact or a replacement for
            # these bytes. Store them outside the strict empty payload, bound
            # by the immutable snapshot hash and an explicit transport hash.
            native_input = {key: deepcopy(payload[key]) for key in (
                "raw", "_uzi_raw_result", "_uzi_root_fields", "_uzi_top_level_fields",
            ) if key in payload}
            query_manifest["native_empty_input"] = {
                "version": EMPTY_INPUT_VERSION, "payload": native_input,
                "content_hash": canonical_hash(native_input),
            }
            payload = {}
        recovery_receipt = snapshot.get("historical_recovery_receipt")
        if isinstance(recovery_receipt, Mapping):
            query_manifest["historical_recovery_receipt"] = deepcopy(dict(recovery_receipt))
        wave_timing = snapshot.get("wave_timing") or facts.get("_wave_timing") or (
            facts.get("_uzi_raw_result", {}).get("_wave_timing")
            if isinstance(facts.get("_uzi_raw_result"), Mapping)
            else None
        )
        if isinstance(wave_timing, Mapping):
            query_manifest["wave_timing"] = deepcopy(dict(wave_timing))
        return SnapshotIngestInput(
            symbol=symbol,
            market=market,
            exchange_timezone=exchange_timezone,
            dimension=dimension,
            contract_version=self.registry.contract_version,
            as_of_date=as_of_date,
            status=status,
            payload=payload,
            effective_at=cutoff_at if reconstruction_safe else observed_at,
            published_at=published_at,
            observed_at=observed_at,
            ingested_at=datetime.now(timezone.utc),
            source_version="uzi-3.9.4-b3665e8",
            source_priority=int(proof.source.get("chain_position") or 0) + 10,
            origin="provider",
            query_manifest=query_manifest,
            validation={
                "adapter": "cognitrade_uzi_native_gate_v1",
                "semantic_errors": semantic_errors,
                "native_available": native_available,
                "native_quality_status": declared_status,
                "native_gate_passed": native_available,
                "pit_safe": pit_safe,
                "audit_passed": not semantic_errors and pit_safe,
                "audit_errors": semantic_errors,
            },
            field_sources=self._field_source_projection(
                snapshot=snapshot, facts=facts, raw=raw, provider_id=provider_id,
                price_evidence=price_evidence if dimension == "2_kline" else None,
            ),
            evidence=evidence,
            observation_metadata={
                "native_snapshot_date": snapshot.get("snapshot_date"),
                "native_fallback_applied": bool(snapshot.get("fallback_applied")),
                "collection_outcome": query_manifest.get("collection_outcome"),
            },
            collection_task_id=collection_task_id,
            provider_attempt_id=provider_attempt_id,
        )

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

        observed_at = datetime.now(timezone.utc)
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
            evidence=[
                EvidenceInput(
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
                    metadata={
                        "reason_code": reason_code,
                        "excluded_from_scoring": True,
                    },
                )
            ],
            observation_metadata={"disclosure_only": True},
            collection_task_id=collection_task_id,
            provider_attempt_id=provider_attempt_id,
        )

    @staticmethod
    def _field_source_projection(
        *, snapshot: Mapping[str, Any], facts: dict[str, Any],
        raw: dict[str, Any], provider_id: str, price_evidence: Any = None,
    ) -> dict[str, Any]:
        """Retain field lineage when the facts acquire persisted payload scopes.

        A native value and a recovered fact can share a name but have different
        providers. Only bind a copied value to another scope when its value is
        unchanged; explicit scoped bindings always win over generated aliases.
        """
        declared = snapshot.get("field_sources")
        declared = deepcopy(dict(declared)) if isinstance(declared, Mapping) else {}
        sources = {"$": provider_id, **declared}
        absent = object()

        def value_at(value: Any, path: str) -> Any:
            part, _, rest = path.partition(".")
            if isinstance(value, (list, tuple)):
                if part == "*":
                    return [value_at(item, rest) if rest else item for item in value]
                if not part.isdigit() or int(part) >= len(value):
                    return absent
                child = value[int(part)]
            elif isinstance(value, Mapping) and part in value:
                child = value[part]
            else:
                return absent
            return value_at(child, rest) if rest else child

        envelope = facts.get("_uzi_raw_result")
        envelope = envelope if isinstance(envelope, Mapping) else {}
        native = envelope.get("data")
        native = native if isinstance(native, Mapping) else {}
        native_prefix = "_uzi_raw_result.data."
        for path, source in declared.items():
            if path == "$" or path.startswith(("raw.", "_uzi_")):
                continue
            raw_value, fact_value = value_at(raw, path), value_at(facts, path)
            if raw_value is not absent and (fact_value is absent or fact_value == raw_value):
                sources.setdefault("raw." + path, deepcopy(source))
            native_value = value_at(native, path)
            if native_value is not absent and (fact_value is absent or fact_value == native_value):
                sources.setdefault(native_prefix + path, deepcopy(source))

        # Native envelope lineage is more specific than the recovered-fact map.
        native_sources = envelope.get("field_sources")
        native_sources = dict(native_sources) if isinstance(native_sources, Mapping) else {}
        native_sources.update({path[len(native_prefix):]: source for path, source in declared.items()
                               if path.startswith(native_prefix)})
        for path, source in native_sources.items():
            native_path = native_prefix + path
            if path == "$":
                sources.setdefault(native_prefix.rstrip("."), deepcopy(source))
                continue
            if native_path not in declared:
                sources[native_path] = deepcopy(source)
            native_value = value_at(native, path)
            if (native_value is not absent and value_at(raw, path) == native_value
                    and "raw." + path not in declared):
                sources["raw." + path] = deepcopy(source)

        if isinstance(price_evidence, Mapping):
            evidence_sources = price_evidence.get("field_sources")
            if isinstance(evidence_sources, Mapping):
                for path, source in evidence_sources.items():
                    # Independent replay facts replace the normalized copies,
                    # while the retained native envelope stays immutable.
                    sources[path] = deepcopy(source)
                    if path != "$" and value_at(raw, path) is not absent:
                        sources["raw." + path] = deepcopy(source)
        return sources

    @staticmethod
    def _raw_data(facts: dict[str, Any]) -> dict[str, Any]:
        envelope = facts.get("_uzi_raw_result")
        if isinstance(envelope, Mapping) and isinstance(envelope.get("data"), Mapping):
            raw = dict(envelope["data"])
        else:
            raw = {
                key: value
                for key, value in facts.items()
                if not str(key).startswith("_") and key not in {"availability"}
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
            current = raw.get(field)
            current_missing = native_empty_value(current)
            if field not in raw or current_missing:
                raw[field] = value
        return raw

    @staticmethod
    def _provider_failure_errors(trace: Sequence[Mapping[str, object]]) -> list[str]:
        """Project sanitized source-attempt failures into task diagnostics."""

        errors: list[str] = []
        for row in trace:
            status = str(row.get("status") or "").strip().lower()
            if status in {"available", "success", "succeeded", "skipped"}:
                continue
            provider = str(
                row.get("provider_id") or row.get("source_id") or "unknown_provider"
            ).strip()
            error_type = str(row.get("error_type") or status or "Unavailable").strip()
            errors.append(
                f"provider {provider}: {status or 'unavailable'} ({error_type})"
            )
        return errors

    @staticmethod
    def _timestamp(value: Any) -> datetime:
        if isinstance(value, datetime):
            resolved = value
        else:
            try:
                resolved = datetime.fromisoformat(
                    str(value or "").replace("Z", "+00:00")
                )
            except ValueError:
                resolved = datetime.now(timezone.utc)
        if resolved.tzinfo is None:
            resolved = resolved.replace(tzinfo=timezone.utc)
        return resolved.astimezone(timezone.utc)

    @staticmethod
    def _unadjusted_kline_ohlcv(
        facts: Mapping[str, Any],
        raw: Mapping[str, Any],
    ) -> list[dict[str, Any]]:
        native_result = facts.get("_uzi_raw_result")
        candidates = (
            native_result.get("_unadjusted_ohlcv")
            if isinstance(native_result, Mapping)
            else None,
            facts.get("_unadjusted_ohlcv"),
            raw.get("_unadjusted_ohlcv"),
        )
        for candidate in candidates:
            if isinstance(candidate, list) and candidate:
                return deepcopy(candidate)
        return []

    def _normalize_payload(
        self,
        dimension: str,
        raw: dict[str, Any],
        *,
        facts: dict[str, Any],
        snapshot: dict[str, Any],
        symbol: str,
        market: str,
        observed_at: datetime,
    ) -> tuple[dict[str, Any], list[str]]:
        payload: dict[str, Any] = {"raw": raw}
        native_result = facts.get("_uzi_raw_result")
        if isinstance(native_result, Mapping):
            # Preserve the exact DimResult envelope (including the distinction
            # between legacy top-level error and pipeline _pipeline.error).
            # UZI self-review reads those locations differently.
            payload["_uzi_raw_result"] = {
                key: value
                for key, value in native_result.items()
                if key != "_unadjusted_ohlcv"
            }
        execution = facts.get("_uzi_execution")
        if isinstance(execution, Mapping) and execution.get("input_contract"):
            # Version the collection boundary in audit metadata, not native data.
            payload["_uzi_execution"] = {
                key: execution[key] for key in ("lane", "input_contract") if key in execution
            }
            if isinstance(execution.get("search_budget"), Mapping):
                payload["_uzi_execution"]["search_budget"] = deepcopy(dict(execution["search_budget"]))
        if dimension == "0_basic":
            price = first_yi_float(raw.get("price"))
            market_cap = first_yi_float(raw.get("market_cap_raw"), raw.get("market_cap"))
            shares = first_yi_float(
                raw.get("shares_outstanding"), raw.get("total_shares")
            )
            if shares is None and price not in (None, 0) and market_cap is not None:
                shares = market_cap / price
            payload.update(
                symbol=str(raw.get("code") or symbol),
                market=market,
                industry=raw.get("industry"),
                currency=raw.get("currency")
                or ("CNY" if market.upper().startswith("CN") else None),
                price=price,
                market_cap=market_cap,
                shares_outstanding=shares,
                observed_at=observed_at.isoformat(),
            )
        elif dimension == "1_financials":
            years = list(raw.get("financial_years") or [])
            histories = {
                "revenue": list(raw.get("revenue_history") or []),
                "net_profit": list(raw.get("net_profit_history") or []),
                "roe": list(raw.get("roe_history") or []),
            }
            payload["periods"] = [
                {
                    "period": str(year),
                    **{
                        key: values[index]
                        for key, values in histories.items()
                        if index < len(values)
                    },
                }
                for index, year in enumerate(years)
            ]
            payload["latest"] = raw
        elif dimension == "2_kline":
            history = (
                facts.get("history")
                if isinstance(facts.get("history"), Mapping)
                else {}
            )
            full_history = history.get("bars") if isinstance(history, Mapping) else None
            unadjusted_ohlcv = self._unadjusted_kline_ohlcv(facts, raw)
            payload.update(
                ohlcv=list(
                    unadjusted_ohlcv
                    or raw.get("ohlcv")
                    or full_history
                    or raw.get("bars")
                    or raw.get("candles_60d")
                    or []
                ),
                corporate_actions=list(raw.get("corporate_actions") or []),
                adjustment_factors=list(raw.get("adjustment_factors") or []),
                indicators=raw.get("indicators") or {},
            )
        elif dimension == "3_macro":
            payload["observations"] = self._items(
                raw.get("observations"),
                raw.get("web_search_snippets"),
                raw.get("macro_headlines_playwright"),
            )
        elif dimension == "4_peers":
            comparison = raw.get("comparison")
            nested_peers = (
                comparison.get("peers") if isinstance(comparison, Mapping) else None
            )
            # Host peer snapshots wrap rows in comparison; retain the native
            # top-level shapes' precedence and preserve each source row. This
            # alias does not relax the comparable-count or evidence contract.
            peers = list(
                raw.get("peer_table")
                or raw.get("peers")
                or (nested_peers if isinstance(nested_peers, list) else [])
            )
            payload.update(
                target=raw.get("self")
                or (raw.get("global_peer_comparison") or {}).get("target")
                or {},
                peers=[
                    row
                    for row in peers
                    if not isinstance(row, Mapping) or not row.get("is_self")
                ],
                classification_version=raw.get("classification_version")
                or raw.get("industry"),
            )
        elif dimension == "5_chain":
            payload.update(
                segments=raw.get("main_business_raw")
                or raw.get("main_business_breakdown")
                or [],
                upstream=raw.get("upstream"),
                downstream=raw.get("downstream"),
                concentration=raw.get("concentration")
                or {
                    "client": raw.get("client_concentration"),
                    "supplier": raw.get("supplier_concentration"),
                },
            )
        elif dimension == "6_research":
            payload.update(
                reports=list(raw.get("recent_reports") or raw.get("reports") or []),
                query_status={
                    "status": "success",
                    "result_count": raw.get("report_count"),
                },
                summary=raw,
            )
        elif dimension == "7_industry":
            payload.update(
                classification=raw.get("classification") or raw.get("industry"),
                valuation=raw.get("valuation") or raw.get("industry_pe"),
                growth=raw.get("growth") or raw.get("industry_growth"),
                tam=raw.get("tam") or raw.get("market_size"),
                penetration=raw.get("penetration"),
                cycle=raw.get("cycle") or raw.get("lifecycle"),
            )
        elif dimension == "8_materials":
            payload.update(
                exposure={
                    "core_material": raw.get("core_material"),
                    "cost_share": raw.get("cost_share"),
                    "import_dependency": raw.get("import_dep"),
                    "detail": raw.get("materials_detail"),
                },
                prices=list(raw.get("prices") or raw.get("price_history_12m") or []),
            )
        elif dimension == "9_futures":
            payload.update(
                contract_mapping=raw.get("contract_mapping")
                or raw.get("linked_contract"),
                prices=list(
                    raw.get("prices")
                    or raw.get("contract_prices")
                    or raw.get("price_history_60d")
                    or []
                ),
                trend=raw.get("contract_trend"),
            )
        elif dimension == "10_valuation":
            valuation_history = (
                raw.get("history")
                or raw.get("valuation_history")
                or facts.get("valuation_history")
                or raw.get("pe_history")
                or []
            )
            payload.update(
                pe=raw.get("pe"),
                pb=raw.get("pb"),
                history=list(valuation_history)
                if isinstance(valuation_history, (list, tuple))
                else [],
                percentiles={
                    "pe": raw.get("pe_quantile"),
                    "pb": raw.get("pb_quantile"),
                },
                industry_pe=raw.get("industry_pe"),
                denominators=raw.get("denominators") or {},
                shares_outstanding=raw.get("shares_outstanding")
                or raw.get("total_shares"),
            )
        elif dimension == "11_governance":
            payload.update(
                controller=raw.get("controller") or raw.get("actual_controller"),
                pledges=list(raw.get("pledge") or raw.get("pledges") or []),
                ownership_changes=list(
                    raw.get("insider_trades_1y") or raw.get("ownership_changes") or []
                ),
                penalties=list(raw.get("penalties") or raw.get("punishments") or []),
            )
        elif dimension == "12_capital_flow":
            northbound = raw.get("northbound") or raw.get("hsgt") or []
            if isinstance(northbound, Mapping):
                northbound = (
                    northbound.get("flow_history")
                    or northbound.get("history")
                    or northbound.get("rows")
                    or []
                )
            institutions = raw.get("institutions") or raw.get("institution_holders")
            if not institutions and isinstance(
                raw.get("institutional_history"), Mapping
            ):
                history = raw["institutional_history"]
                quarters = list(history.get("quarters") or [])
                fund_values = list(history.get("fund") or [])
                qfii_values = list(history.get("qfii") or [])
                social_security_values = list(history.get("shehui") or [])
                institutions = [
                    {
                        "period": period,
                        "fund": fund_values[index]
                        if index < len(fund_values)
                        else None,
                        "qfii": qfii_values[index]
                        if index < len(qfii_values)
                        else None,
                        "social_security": social_security_values[index]
                        if index < len(social_security_values)
                        else None,
                    }
                    for index, period in enumerate(quarters)
                ]
            events = raw.get("events")
            if not events:
                events = [
                    {"event_type": event_type, **dict(row)}
                    for event_type, rows in (
                        (
                            "block_trade",
                            raw.get("block_trades_recent")
                            or raw.get("block_trades")
                            or [],
                        ),
                        ("unlock", raw.get("unlock_recent") or raw.get("unlock") or []),
                        ("unlock_schedule", raw.get("unlock_schedule") or []),
                    )
                    for row in rows
                    if isinstance(row, Mapping)
                ]
            payload.update(
                money_flow=raw.get("money_flow")
                or raw.get("main_flow")
                or raw.get("recent_flows")
                or raw.get("main_fund_flow_20d"),
                northbound=list(northbound),
                margin=raw.get("margin")
                or raw.get("margin_detail")
                or raw.get("margin_recent"),
                shareholder_counts=raw.get("shareholder_counts")
                or raw.get("holder_counts")
                or raw.get("holder_count_history"),
                institutions=institutions or [],
                events=events or [],
            )
        elif dimension == "13_policy":
            payload["policies"] = self._items(
                raw.get("policies"),
                raw.get("snippets"),
                {
                    key: raw.get(key)
                    for key in ("policy_dir", "subsidy", "monitoring", "anti_trust")
                },
            )
        elif dimension == "14_moat":
            payload.update(
                factors=raw.get("factors")
                or raw.get("scores")
                or {
                    key: raw.get(key)
                    for key in ("intangible", "switching", "network", "scale")
                },
                research_and_development=raw.get("research_and_development")
                or raw.get("rd_summary"),
            )
        elif dimension == "15_events":
            events = self._items(
                raw.get("events"),
                raw.get("event_timeline"),
                raw.get("recent_notices"),
                raw.get("recent_news"),
            )
            payload.update(
                events=events,
                query_status={
                    "status": "success" if raw else "unknown",
                    "notice_count": raw.get("disclosures_count"),
                    "news_count": raw.get("news_count"),
                },
                truncation=raw.get("truncation") or {"latest_policy_cap": 30},
            )
        elif dimension == "16_lhb":
            payload.update(
                records=list(raw.get("lhb_records") or raw.get("records") or []),
                query_status={
                    "status": "success" if "lhb_count_30d" in raw else "unknown",
                    "result_count": len(raw.get("lhb_records") or raw.get("records") or []),
                    "listing_days": raw.get("lhb_count_30d"),
                },
            )
        elif dimension == "17_sentiment":
            payload.update(
                items=self._items(
                    raw.get("items"),
                    raw.get("news_samples"),
                    raw.get("platform_snippets"),
                    raw.get("news_multi_source"),
                ),
                query_status={
                    "platforms": raw.get("platform_hits"),
                    "news_sources_ok": raw.get("news_sources_ok"),
                    "data_available": raw.get("sentiment_data_available"),
                },
            )
        elif dimension == "18_trap":
            signals = list(raw.get("signals") or [])
            if not signals:
                hits = {
                    str(row.get("signal") or row.get("id") or index): row
                    for index, row in enumerate(raw.get("signals_hit_detail") or [])
                    if isinstance(row, Mapping)
                }
                signals = [
                    {
                        "id": index,
                        "status": "hit" if str(index) in hits else "insufficient",
                        "evidence": hits.get(str(index)),
                    }
                    for index in range(1, 9)
                ]
            payload["signals"] = signals
        elif dimension == "19_contests":
            payload.update(
                results=self._items(
                    raw.get("results"),
                    raw.get("xueqiu_cubes"),
                    raw.get("tgb_mentions"),
                    raw.get("ths_simu"),
                ),
                authorization_status=raw.get("authorization_status")
                or (raw.get("xueqiu_meta") or {}).get("status")
                or "unknown",
                query_status=raw.get("query_status") or raw.get("summary") or {},
            )
        elif dimension == "6_fund_holders":
            holder_data = raw.get("fund_managers") or raw
            if not isinstance(holder_data, Mapping):
                holder_data = {
                    "funds": holder_data if isinstance(holder_data, list) else []
                }
            payload.update(
                reporting_period=holder_data.get("reporting_period")
                or holder_data.get("quarter")
                or holder_data.get("period"),
                funds=holder_data.get("funds")
                or holder_data.get("holders")
                or holder_data.get("fund_managers")
                or [],
                top_holders=holder_data.get("top_holders")
                or holder_data.get("top100")
                or holder_data.get("funds")
                or [],
                nav_history=holder_data.get("nav_history")
                or holder_data.get("fund_stats")
                or [],
            )
        elif dimension == "similar_stocks":
            rows = raw.get("similar_stocks") or raw.get("stocks") or []
            payload.update(
                classification_version=raw.get("classification_version")
                or raw.get("industry")
                or "uzi-3.9.4-static-map",
                stocks=list(rows) if isinstance(rows, list) else [],
            )

        contract = self.registry.get(dimension)
        if contract.field_contract_basis == "native_uzi":
            quality = native_field_quality(dimension, {"raw": raw})
            return payload, [
                f"native required field missing: {field}"
                for field in quality["missing_required"]
            ]
        query_provable_empty_fields = {
            requirement.path
            for requirement in contract.field_query_requirements
            if requirement.allow_empty
        }
        missing = [
            field
            for field in contract.required_fields
            if not self._path_present(payload, field)
            and field not in query_provable_empty_fields
        ]
        semantic_errors = [f"missing normalized field: {field}" for field in missing]
        if dimension == "2_kline" and len(payload.get("ohlcv") or []) < 260:
            semantic_errors.append("unadjusted OHLCV has fewer than 260 trading days")
        if dimension == "4_peers" and len(payload.get("peers") or []) < 3:
            semantic_errors.append("fewer than three valid comparable companies")
        if dimension == "18_trap" and any(
            row.get("status") == "insufficient"
            for row in payload.get("signals") or []
            if isinstance(row, Mapping)
        ):
            semantic_errors.append("one or more trap signals lack evidence")
        return payload, list(dict.fromkeys(semantic_errors))

    @classmethod
    def _items(cls, *values: Any) -> list[Any]:
        output: list[Any] = []
        for value in values:
            if value is None or value == "" or value == "—":
                continue
            if isinstance(value, list):
                output.extend(item for item in value if item not in (None, "", "—"))
            elif isinstance(value, Mapping):
                for key, item in value.items():
                    if isinstance(item, list):
                        output.extend(item)
                    elif item not in (None, "", "—", []):
                        output.append({"category": key, "value": item})
            else:
                output.append(value)
        return output

    @staticmethod
    def _path_present(payload: Mapping[str, Any], path: str) -> bool:
        value: Any = payload
        for token in path.split("."):
            if not isinstance(value, Mapping) or token not in value:
                return False
            value = value[token]
        if value is None or value == "":
            return False
        return not (isinstance(value, (list, dict, tuple)) and not value)


__all__ = ["UziSnapshotAdapter"]
