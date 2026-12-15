from __future__ import annotations

import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, date, datetime, time
from typing import Any, Literal
from zoneinfo import ZoneInfo

from pydantic import ValidationError

from research_system.common.failures import record_runtime_failure
from research_system.common.numbers import parse_non_boolean_float
from research_system.common.timeutil import parse_calendar_date
from research_system.contracts.instruments import SecurityIdentity
from research_system.market_data.contracts import (
    EvidenceGrade,
    EvidenceInput,
    SnapshotIngestInput,
    SnapshotStatus,
    canonical_hash,
    cutoff_at_for_date,
    require_aware_utc,
)
from research_system.market_data.dimension_contracts import DimensionRegistry
from research_system.market_data.fund_holdings_contracts import (
    FUND_HOLDINGS_CONTRACT_VERSION,
    FUND_TOP_HOLDINGS_COUNT,
    FUND_TOP_HOLDINGS_DIMENSION,
    FUND_TOP_HOLDINGS_REGISTRY,
    FundHoldingsLineage,
    FundTopHolding,
    FundTopHoldingsPayload,
    payload_as_json,
    validate_fund_top_holdings_ingest,
)
from research_system.market_data.instruments import (
    AssetType,
    SecurityIdentityError,
    SecurityIdentityResolver,
)
from research_system.runtime.domain_packs.finance import finance

_holdings = finance.holdings
FundHoldingReportError = _holdings.FundHoldingReportError
freeze_fund_holdings = _holdings.freeze_fund_holdings


class FundHoldingsAdapterError(ValueError):
    """A malformed adapter call, distinct from an auditable provider data gap."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = str(code)
        self.message = str(message)


_Role = Literal["parent_holdings", "parent_target_allocation", "target_holdings"]
_TimeBasis = Literal["observed_at_current_day", "provider_published_at", "immutable_first_seen_at"]


@dataclass(frozen=True)
class _FundDocument:
    envelope: dict[str, object]
    content: Mapping[str, Any]
    candidate: Mapping[str, Any]
    code: str
    name: str
    fund_type: str | None
    identity: SecurityIdentity


@dataclass(frozen=True)
class _HoldingWindow:
    as_of: date
    zone: str
    observed: datetime
    ingested: datetime
    local_date: date
    cutoff: datetime

    @property
    def current(self) -> bool:
        return self.local_date == self.as_of and self.observed <= self.cutoff


@dataclass(frozen=True)
class _Disclosure:
    source: str
    fund_of_funds: bool
    parent_allocation: float | None
    period: date | None
    holdings: list[FundTopHolding]
    artifact_id: object
    target_code: object


@dataclass(frozen=True)
class _Provenance:
    references: list[Mapping[str, Any]]
    lineage: list[FundHoldingsLineage]
    visibility: str
    availability: datetime


class FundTopHoldingsSnapshotAdapter:
    """Convert FundSnapshotSkill output into the strict parent-fund PIT slot.

    The adapter is intentionally network-free.  It accepts either the raw dict
    returned by ``FundSnapshotSkill.run`` or an ArtifactRecord-like
    ``fund_snapshot`` envelope and uses ``freeze_fund_holdings`` for the existing
    direct/ETF-feeder selection semantics.
    """

    def __init__(
        self,
        *,
        identity_resolver: SecurityIdentityResolver | None = None,
        registry: DimensionRegistry = FUND_TOP_HOLDINGS_REGISTRY,
    ) -> None:
        if registry.contract_version != FUND_HOLDINGS_CONTRACT_VERSION:
            raise ValueError("fund holdings adapter requires its independent PIT contract")
        if registry.dimension_ids != (FUND_TOP_HOLDINGS_DIMENSION,):
            raise ValueError("fund holdings adapter requires the one-slot registry")
        self.identity_resolver = identity_resolver or SecurityIdentityResolver()
        self.registry = registry

    def adapt(
        self,
        artifact_or_skill_output: Mapping[str, Any],
        *,
        fund_code: str,
        as_of_date: date,
        exchange_timezone: str = "Asia/Shanghai",
        top_n: int = FUND_TOP_HOLDINGS_COUNT,
        observed_at: datetime | None = None,
        collection_task_id: str | None = None,
        provider_attempt_id: str | None = None,
    ) -> SnapshotIngestInput:
        if int(top_n) != FUND_TOP_HOLDINGS_COUNT:
            raise FundHoldingsAdapterError(
                "fund_top_n_contract_mismatch",
                f"基金持仓 PIT 合同固定要求前 {FUND_TOP_HOLDINGS_COUNT} 只 A 股",
            )
        if exchange_timezone != "Asia/Shanghai":
            raise FundHoldingsAdapterError(
                "fund_timezone_invalid",
                "中国公募基金持仓合同必须使用 Asia/Shanghai",
            )
        resolved_as_of = parse_holdings_date(as_of_date)
        envelope, content = self._artifact(artifact_or_skill_output)
        observed = self._observed_at(envelope, content, override=observed_at)
        ingested = max(datetime.now(UTC), observed)
        observed_local_date = observed.astimezone(
            ZoneInfo(exchange_timezone)
        ).date()
        cutoff = (
            observed
            if resolved_as_of == observed_local_date
            else cutoff_at_for_date(resolved_as_of, exchange_timezone)
        )
        window = _HoldingWindow(resolved_as_of, exchange_timezone, observed, ingested, observed_local_date, cutoff)
        document = self._parse_document(envelope, content, self._fund_code(fund_code))
        errors: list[str] = []
        disclosure = self._select_holdings(document, resolved_as_of, errors)
        provenance = self._lineage(document, disclosure, window, errors)
        evidence = self._evidence(
            provenance=provenance, document=document, holdings=disclosure.holdings,
            observed_at=observed, pit_safe=not errors,
        )
        manifest = self._query_manifest(
            as_of_date=resolved_as_of, cutoff_at=cutoff, holding_source=disclosure.source,
            holdings=disclosure.holdings, lineage=provenance.lineage,
            visibility_mode=provenance.visibility, selection_complete=not errors,
            source_refs=provenance.references,
        )
        status, payload = _parse_payload(document, disclosure, provenance, window, errors)
        snapshot = _parse_ingest(
            document, disclosure, provenance, window, status, payload, evidence, manifest, errors,
            collection_task_id, provider_attempt_id,
        )
        if snapshot.status == SnapshotStatus.AVAILABLE:
            # Evidence bindings are stricter than the payload's structural validation.
            validate_fund_top_holdings_ingest(snapshot)
        return snapshot

    def _parse_document(
        self, envelope: dict[str, object], content: Mapping[str, Any], code: str,
    ) -> _FundDocument:
        candidate = self._candidate(content, code)
        name = str(candidate.get("fund_name") or code).strip()
        fund_type = str(candidate.get("fund_type") or "").strip() or None
        try:
            identity = self.identity_resolver.resolve_fund(
                code, name=name, fund_type=fund_type, resolution_source="fund_snapshot_artifact",
            )
        except SecurityIdentityError as exc:
            raise FundHoldingsAdapterError(exc.code, exc.message) from exc
        return _FundDocument(envelope, content, candidate, code, name, fund_type, identity)

    def _select_holdings(
        self, document: _FundDocument, as_of: date, errors: list[str],
    ) -> _Disclosure:
        envelope = document.envelope
        try:
            # Ask the existing freezer for up to twenty disclosed rows, then
            # select ten supported A-shares.  This allows an unsupported row to
            # be skipped without silently reducing a nominal top-ten report.
            frozen: Mapping[str, Any] = freeze_fund_holdings(
                [envelope],
                fund_code=document.code,
                source_artifact_id=str(envelope.get("artifact_id") or "") or None,
                now=as_of,
                top_n=20,
            )
        except FundHoldingReportError as exc:
            errors.append(f"fund_holdings_unavailable:{exc.__class__.__name__}")
            errors.append("holding_disclosure_date_missing")
            errors.append(f"supported_a_share_count:0;expected:{FUND_TOP_HOLDINGS_COUNT}")
            # The data-gap payload identifies the requested direct disclosure.
            return _Disclosure(
                "direct_equity_disclosure", False, None, None, [],
                str(envelope.get("artifact_id") or ""), None,
            )

        disclosure_date = parse_calendar_date(frozen.get("disclosure_date"))
        if disclosure_date is None:
            errors.append("holding_disclosure_date_missing")
        elif disclosure_date > as_of:
            errors.append("holding_disclosure_period_after_as_of")

        holding_source = str(
            frozen.get("holding_source") or "direct_equity_disclosure"
        )
        is_fund_of_funds = bool(frozen.get("is_fund_of_funds"))
        target = _parse_target(document.candidate) if is_fund_of_funds or holding_source == "target_etf_lookthrough" else None
        parent_allocation = (
            parse_non_boolean_float(target.get("weight_pct"))
            if is_fund_of_funds and target is not None else None
        )
        if is_fund_of_funds and parent_allocation is None:
            errors.append("target_fund_allocation_weight_missing")

        holdings = self._holdings(
            frozen,
            disclosure_date=disclosure_date,
            holding_source=holding_source,
            parent_allocation=parent_allocation,
            errors=errors,
        )
        if len(holdings) != FUND_TOP_HOLDINGS_COUNT:
            errors.append(
                f"supported_a_share_count:{len(holdings)};expected:{FUND_TOP_HOLDINGS_COUNT}"
            )

        return _Disclosure(
            holding_source, is_fund_of_funds, parent_allocation, disclosure_date,
            holdings, frozen.get("source_artifact_id"), target.get("code") if target is not None else None,
        )

    def _holdings(
        self,
        frozen: Mapping[str, Any],
        *,
        disclosure_date: date | None,
        holding_source: str,
        parent_allocation: float | None,
        errors: list[str],
    ) -> list[FundTopHolding]:
        rows: list[FundTopHolding] = []
        seen: set[str] = set()
        for raw in list(frozen.get("holdings") or []):
            if not isinstance(raw, Mapping) or raw.get("supported") is not True:
                continue
            identity = self._parse_stock(raw)
            if identity is None or identity.symbol in seen:
                continue
            seen.add(identity.symbol)
            effective_weight = parse_non_boolean_float(raw.get("fund_weight_pct"))
            disclosed_weight = (
                parse_non_boolean_float(raw.get("target_security_weight_pct"))
                if holding_source == "target_etf_lookthrough" else effective_weight
            )
            if effective_weight is None or disclosed_weight is None:
                errors.append(f"holding_weight_missing:{identity.symbol}")
                continue
            if disclosure_date is None:
                continue
            try:
                rows.append(
                    FundTopHolding.model_validate({
                        "rank": len(rows) + 1,
                        "source_rank": max(1, int(raw.get("rank") or len(rows) + 1)),
                        "symbol": identity.symbol,
                        "code": identity.code,
                        "name": str(raw.get("name") or identity.name or identity.code).strip(),
                        "exchange": identity.exchange,
                        "fund_weight_pct": effective_weight,
                        "disclosed_weight_pct": disclosed_weight,
                        "holding_source": holding_source,
                        "disclosure_date": disclosure_date,
                    })
                )
            except (TypeError, ValueError) as exc:
                errors.append(f"holding_contract_invalid:{identity.symbol}:{exc}")
            if len(rows) == FUND_TOP_HOLDINGS_COUNT:
                break
        if parent_allocation is not None:
            for row in rows:
                expected = round(row.disclosed_weight_pct * parent_allocation / 100.0, 6)
                if abs(row.fund_weight_pct - expected) > 0.000001:
                    errors.append(f"lookthrough_weight_mismatch:{row.symbol}")
        return rows

    def _parse_stock(self, raw: Mapping[str, Any]) -> SecurityIdentity | None:
        try:
            identity = self.identity_resolver.resolve_stock(
                str(raw.get("symbol") or ""), name=str(raw.get("name") or "") or None,
            )
        except SecurityIdentityError as exc:
            # An unsupported disclosure row cannot count towards the required ten A-shares.
            record_runtime_failure("fund.holdings.stock_identity", exc)
            return None
        if identity.asset_type != AssetType.STOCK or identity.market != "CN_EQUITY":
            return None
        return identity

    def _lineage(
        self, document: _FundDocument, disclosure: _Disclosure, window: _HoldingWindow,
        errors: list[str],
    ) -> _Provenance:
        source_refs = self._source_refs(document.envelope, document.content)
        roles: tuple[tuple[_Role, str], ...] = (
            ("parent_target_allocation", "fund_target_disclosure"),
            ("target_holdings", "fund_target_etf_holdings"),
        ) if disclosure.source == "target_etf_lookthrough" else (
            ("parent_holdings", "fund_direct_equity_holdings"),
        )
        lineage: list[FundHoldingsLineage] = []
        initial_errors = len(errors)
        for role, source_type in roles:
            ref = next((row for row in source_refs if str(row.get("type") or "") == source_type), None)
            if ref is None:
                errors.append(f"required_lineage_source_missing:{source_type}")
                continue
            source_id = _source_id(ref)
            provider = str(ref.get("provider") or "fund_snapshot_skill").strip()
            if not source_id or not provider:
                errors.append(f"lineage_source_identity_missing:{source_type}")
                continue
            instrument, period = self._parse_instrument(document, disclosure, role)
            if period is None or not instrument:
                errors.append(f"lineage_period_or_instrument_missing:{role}")
                continue
            proof = self._publication_proof(ref, document.candidate, role, window)
            if proof is None:
                errors.append(f"historical_lineage_proof_missing:{role}")
                continue
            published, basis = proof
            if published > window.cutoff:
                errors.append(f"lineage_published_after_cutoff:{role}")
            lineage.append(
                FundHoldingsLineage(
                    role=role, instrument_code=instrument, period_end=period,
                    published_at=published, source_id=source_id, provider=provider,
                    publication_time_basis=basis,
                )
            )
        visibility = "observed_by_cutoff" if window.current else "immutable_published_by_cutoff"
        if not window.current and len(errors) != initial_errors:
            errors.append("historical_pit_reconstruction_not_proven")
        if window.as_of > window.local_date:
            errors.append("future_as_of_not_supported")
        availability = max((item.published_at for item in lineage), default=window.observed)
        if availability > window.cutoff:
            errors.append("fund_holdings_not_visible_by_cutoff")
        return _Provenance(source_refs, lineage, visibility, availability)

    def _parse_instrument(
        self, document: _FundDocument, disclosure: _Disclosure, role: _Role,
    ) -> tuple[str | None, date | None]:
        if role == "parent_target_allocation":
            return document.code, parse_calendar_date(document.candidate.get("target_fund_period"))
        if role == "target_holdings":
            target_code = disclosure.target_code
            return self._fund_code(target_code) if target_code else None, disclosure.period
        return document.code, disclosure.period

    def _publication_proof(
        self, ref: Mapping[str, Any], candidate: Mapping[str, Any], role: _Role, window: _HoldingWindow,
    ) -> tuple[datetime, _TimeBasis] | None:
        explicit = self._source_publication(ref, candidate, role=role)
        immutable = self._immutable_source(ref)
        first_seen = self._timestamp(
            ref.get("first_seen_at") or ref.get("retrieved_at") or ref.get("observed_at")
        )
        if window.current:
            return window.observed, "observed_at_current_day"
        if explicit is not None and immutable:
            return explicit, "provider_published_at"
        if first_seen is not None and immutable:
            return first_seen, "immutable_first_seen_at"
        return None

    @staticmethod
    def _evidence(
        *, provenance: _Provenance, document: _FundDocument, holdings: list[FundTopHolding],
        observed_at: datetime, pit_safe: bool,
    ) -> list[EvidenceInput]:
        if not provenance.lineage:
            return [
                EvidenceInput(
                    provider="fund_snapshot_skill",
                    source_kind="structured",
                    content_hash=canonical_hash(dict(document.content)),
                    published_at=observed_at,
                    observed_at=observed_at,
                    grade=EvidenceGrade.C,
                    immutable_proof=False,
                    metadata={
                        "reason": "required holdings disclosure lineage is unavailable",
                        "field_paths": ["holdings", "lineage"],
                        "immutable_content": True,
                    },
                )
            ]
        grade = (
            EvidenceGrade.A
            if pit_safe and provenance.visibility == "observed_by_cutoff"
            else EvidenceGrade.B
            if pit_safe
            else EvidenceGrade.C
        )
        records = [row.model_dump(mode="json") for row in holdings]
        return [
            _bind_evidence(
                item, next(ref for ref in provenance.references if _source_id(ref) == item.source_id),
                document, records, observed_at, grade,
            )
            for item in provenance.lineage
        ]

    @staticmethod
    def _query_manifest(
        *,
        as_of_date: date,
        cutoff_at: datetime,
        holding_source: str,
        holdings: list[FundTopHolding],
        lineage: list[FundHoldingsLineage],
        visibility_mode: str,
        selection_complete: bool,
        source_refs: list[Mapping[str, Any]],
    ) -> dict[str, object]:
        source_ids = [item.source_id for item in lineage]
        window = {"start": as_of_date.isoformat(), "end": as_of_date.isoformat()}
        source_results = [
            {"source": source_id, "status": "success", "result_count": len(holdings)}
            for source_id in source_ids
        ]
        lineage_results = [
            {"source": source_id, "status": "success", "result_count": 1}
            for source_id in source_ids
        ]
        return {
            "requested_as_of_date": as_of_date.isoformat(),
            "field_queries": {
                "holdings": {
                    "query_window": window,
                    "required_sources": source_ids,
                    "sources": source_results,
                    "result_count": len(holdings),
                },
                "lineage": {
                    "query_window": window,
                    "required_sources": source_ids,
                    "sources": lineage_results,
                    "result_count": len(lineage),
                },
            },
            "coverage": {
                "pit_visibility": visibility_mode,
                "asset_contract": "fund_top_holdings",
                "selection_rule": "latest_disclosure_published_by_cutoff",
                "holding_source": holding_source,
            },
            "selection": {
                "cutoff_at": cutoff_at.isoformat(),
                "complete": selection_complete,
                "selected_source_ids": source_ids,
                "candidates": [
                    {
                        "source_id": item.source_id,
                        "role": item.role,
                        "period_end": item.period_end.isoformat(),
                        "published_at": item.published_at.isoformat(),
                        "selected": True,
                        "reason": "latest_eligible_disclosure",
                    }
                    for item in lineage
                ],
            },
            "native_source_refs": source_refs,
        }

    @staticmethod
    def _artifact(value: Mapping[str, Any]) -> tuple[dict[str, object], Mapping[str, Any]]:
        raw = dict(value)
        if str(raw.get("artifact_type") or "") == "fund_snapshot":
            content = raw.get("content")
            if not isinstance(content, Mapping):
                raise FundHoldingsAdapterError(
                    "fund_snapshot_content_invalid",
                    "fund_snapshot artifact 缺少对象 content",
                )
            return raw, dict(content)
        if not isinstance(raw.get("funds"), list):
            raise FundHoldingsAdapterError(
                "fund_snapshot_output_invalid",
                "输入不是 FundSnapshotSkill 输出或 fund_snapshot artifact",
            )
        content_hash = canonical_hash(raw)
        envelope = {
            "artifact_id": f"fund-skill-{content_hash[:26]}",
            "artifact_type": "fund_snapshot",
            "content": raw,
            "content_hash": content_hash,
            "source_refs": list(raw.get("source_refs") or []),
            "created_at": raw.get("retrieved_at"),
        }
        return envelope, raw

    @staticmethod
    def _candidate(content: Mapping[str, Any], fund_code: str) -> Mapping[str, Any]:
        for row in list(content.get("funds") or []):
            if not isinstance(row, Mapping):
                continue
            code = str(row.get("fund_code") or "").strip().split(".", 1)[0].zfill(6)
            if code == fund_code:
                return dict(row)
        # An unavailable disclosure is bound to an empty candidate in the original evidence hash.
        return {}

    @staticmethod
    def _source_refs(
        envelope: Mapping[str, Any], content: Mapping[str, Any]
    ) -> list[Mapping[str, Any]]:
        rows: list[Mapping[str, Any]] = []
        seen: set[tuple[str, str]] = set()
        for value in [
            *list(envelope.get("source_refs") or []),
            *list(content.get("source_refs") or []),
        ]:
            if not isinstance(value, Mapping):
                continue
            row = dict(value)
            key = (
                str(row.get("type") or ""),
                str(row.get("id") or row.get("uri") or row.get("locator") or ""),
            )
            if not all(key) or key in seen:
                continue
            seen.add(key)
            rows.append(row)
        return rows

    @classmethod
    def _source_publication(
        cls,
        source: Mapping[str, Any],
        candidate: Mapping[str, Any],
        *,
        role: str,
    ) -> datetime | None:
        values = [
            source.get("published_at"),
            source.get("publication_time"),
            source.get("公告日期"),
        ]
        if role == "parent_target_allocation":
            values.append(candidate.get("target_fund_published_at"))
        elif role == "target_holdings":
            values.append(candidate.get("lookthrough_published_at"))
        else:
            values.append(candidate.get("holdings_published_at"))
        return next((parsed for value in values if (parsed := cls._timestamp(value))), None)

    @staticmethod
    def _immutable_source(source: Mapping[str, Any]) -> bool:
        content_hash = str(source.get("content_hash") or "").strip()
        content_ref = str(source.get("content_ref") or "").strip()
        source_id = _source_id(source)
        return bool(
            source.get("immutable_proof") is True
            and re.fullmatch(r"[0-9a-fA-F]{64}", content_hash)
            and source_id == content_ref
            and re.fullmatch(
                r"https://pdf\.dfcfw\.com/pdf/H2_[A-Za-z0-9_-]+_1\.pdf",
                content_ref,
            )
        )

    @classmethod
    def _observed_at(
        cls,
        envelope: Mapping[str, Any],
        content: Mapping[str, Any],
        *,
        override: datetime | None,
    ) -> datetime:
        if override is not None:
            return require_aware_utc(override, field_name="observed_at")
        value = envelope.get("created_at") or content.get("retrieved_at")
        parsed = cls._timestamp(value)
        return parsed or datetime.now(UTC)

    @staticmethod
    def _timestamp(value: Any) -> datetime | None:
        if value is None or value == "":
            return None
        if isinstance(value, datetime):
            resolved = value
        elif isinstance(value, date):
            resolved = datetime.combine(value, time.max, tzinfo=ZoneInfo("Asia/Shanghai"))
        else:
            text = str(value).strip()
            try:
                if len(text) == 10:
                    resolved = datetime.combine(
                        date.fromisoformat(text),
                        time.max,
                        tzinfo=ZoneInfo("Asia/Shanghai"),
                    )
                else:
                    resolved = datetime.fromisoformat(text.replace("Z", "+00:00"))
            except ValueError as exc:
                # A malformed timestamp is not a disclosure proof. Other dated fields remain eligible.
                record_runtime_failure("fund.disclosure_timestamp", exc)
                return None
        if resolved.tzinfo is None or resolved.utcoffset() is None:
            return None
        return resolved.astimezone(UTC)

    @staticmethod
    def _fund_code(value: Any) -> str:
        raw = str(value or "").strip().upper().split(".", 1)[0]
        if not (len(raw) == 6 and raw.isdigit()):
            raise FundHoldingsAdapterError(
                "fund_code_invalid",
                f"基金代码必须为六位数字：{value}",
            )
        return raw


def _bind_evidence(
    item: FundHoldingsLineage, source: Mapping[str, Any], document: _FundDocument,
    records: Sequence[Mapping[str, object]], observed_at: datetime, grade: EvidenceGrade,
) -> EvidenceInput:
    normalized_holdings_binding_hash = canonical_hash(
        {
            "lineage": item.model_dump(mode="json"),
            "holdings": records,
        }
    )
    native_pdf = FundTopHoldingsSnapshotAdapter._immutable_source(source)
    content_hash = (
        str(source.get("content_hash") or "").strip().lower()
        if native_pdf
        else canonical_hash(
            {
                "source_id": item.source_id,
                "role": item.role,
                "candidate": dict(document.candidate),
                "artifact_content_hash": document.envelope.get("content_hash"),
                "content": dict(document.content),
            }
        )
    )
    content_ref = (
        str(source.get("content_ref") or "").strip() if native_pdf else None
    )
    return EvidenceInput(
        provider=item.provider,
        source_url=content_ref,
        source_kind="official_disclosure",
        title=str(source.get("title") or source.get("report_id") or "").strip()
        or None,
        mime_type="application/pdf" if native_pdf else None,
        content_hash=content_hash,
        content_ref=content_ref,
        published_at=item.published_at,
        observed_at=max(observed_at, item.published_at),
        grade=grade,
        immutable_proof=grade in {EvidenceGrade.A, EvidenceGrade.B},
        metadata={
            "source_id": item.source_id,
            "role": item.role,
            "instrument_code": item.instrument_code,
            "period_end": item.period_end.isoformat(),
            "publication_time_basis": item.publication_time_basis,
            "field_paths": ["holdings", "lineage"],
            "immutable_content": True,
            "normalized_holdings_binding_hash": normalized_holdings_binding_hash,
        },
    )


def _source_id(source: Mapping[str, Any]) -> str:
    return str(source.get("id") or source.get("uri") or source.get("locator") or "").strip()


def _parse_target(candidate: Mapping[str, Any]) -> Mapping[str, Any] | None:
    rows = list(candidate.get("target_fund_holdings") or [])
    return rows[0] if rows and isinstance(rows[0], Mapping) else None


def _parse_payload(
    document: _FundDocument, disclosure: _Disclosure, provenance: _Provenance,
    window: _HoldingWindow, errors: list[str],
) -> tuple[SnapshotStatus, dict[str, object]]:
    payload: dict[str, object] = {
        "fund_code": document.code,
        "fund_name": document.name,
        "fund_type": document.fund_type,
        "asset_type": document.identity.asset_type.value,
        "market": document.identity.market,
        "holding_source": disclosure.source,
        "is_fund_of_funds": disclosure.fund_of_funds,
        "requested_top_n": FUND_TOP_HOLDINGS_COUNT,
        "analysis_as_of_date": window.as_of.isoformat(),
        "cutoff_at": window.cutoff.isoformat(),
        "disclosure_date": disclosure.period.isoformat() if disclosure.period else None,
        "availability_at": provenance.availability.isoformat(),
        "parent_allocation_weight_pct": disclosure.parent_allocation,
        "holdings": [item.model_dump(mode="json") for item in disclosure.holdings],
        "lineage": [item.model_dump(mode="json") for item in provenance.lineage],
        "source_artifact_id": str(disclosure.artifact_id or "") or None,
    }
    if errors:
        return SnapshotStatus.DATA_GAP, payload
    try:
        strict_payload = FundTopHoldingsPayload.model_validate(payload)
    except ValidationError as exc:
        errors.append(f"strict_fund_payload_invalid:{exc}")
        return SnapshotStatus.DATA_GAP, payload
    return SnapshotStatus.AVAILABLE, payload_as_json(strict_payload)


def _parse_ingest(
    document: _FundDocument, disclosure: _Disclosure, provenance: _Provenance,
    window: _HoldingWindow, status: SnapshotStatus, payload: dict[str, object],
    evidence: list[EvidenceInput], manifest: dict[str, object], errors: list[str],
    collection_task_id: str | None, provider_attempt_id: str | None,
) -> SnapshotIngestInput:
    content = document.content
    effective = (
        datetime.combine(disclosure.period, time.min, tzinfo=UTC)
        if disclosure.period is not None else window.observed
    )
    return SnapshotIngestInput(
        symbol=document.code,
        market="CN_FUND",
        exchange_timezone=window.zone,
        dimension=FUND_TOP_HOLDINGS_DIMENSION,
        contract_version=FUND_HOLDINGS_CONTRACT_VERSION,
        as_of_date=window.as_of,
        status=status,
        payload=payload,
        effective_at=effective,
        published_at=provenance.availability if status == SnapshotStatus.AVAILABLE else window.observed,
        observed_at=window.observed,
        ingested_at=window.ingested,
        source_version="fund-snapshot-skill-v1",
        source_priority=20,
        origin="provider",
        query_manifest=manifest,
        validation={
            "adapter": "cognitrade_fund_top_holdings_pit_v1",
            "semantic_errors": list(dict.fromkeys(errors)),
            "pit_safe": status == SnapshotStatus.AVAILABLE,
            "visibility_mode": provenance.visibility,
            "fund_identity": document.identity.model_dump(mode="json"),
            "historical_reconstruction": dict(content.get("historical_reconstruction") or {}),
            "provider_errors": list(content.get("provider_errors") or []),
        },
        field_sources={"$": "fund_snapshot_skill"},
        evidence=evidence,
        observation_metadata={
            "source_artifact_id": disclosure.artifact_id,
            "native_quality_status": content.get("quality_status"),
            "native_data_gap": list(content.get("data_gap") or []),
        },
        collection_task_id=collection_task_id,
        provider_attempt_id=provider_attempt_id,
    )


def parse_holdings_date(value: object) -> date:
    resolved = parse_calendar_date(value)
    if resolved is None:
        raise FundHoldingsAdapterError("as_of_date_invalid", "as_of_date 必须是有效日期")
    return resolved


# Short alias for callers that model the slot as a disclosure rather than a
# report child fan-out.  The canonical class name remains explicit above.
FundHoldingsSnapshotAdapter = FundTopHoldingsSnapshotAdapter


__all__ = [
    "FundHoldingsAdapterError",
    "FundHoldingsSnapshotAdapter",
    "FundTopHoldingsSnapshotAdapter",
]
