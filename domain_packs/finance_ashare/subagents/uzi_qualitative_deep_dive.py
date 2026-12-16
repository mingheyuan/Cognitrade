"""Three-way qualitative research for UZI's full Agent workflow.

Collection remains in governed DomainPack skills.  This module receives the
frozen ArtifactBoard snapshots, dispatches the latest UZI qualitative groups
in parallel, and only accepts citations that were present in those artifacts.
It never invents evidence or performs an external UZI runtime call.
"""

from __future__ import annotations

import json
import logging
from collections.abc import Callable, Iterable, Iterator, Mapping, Sequence
from concurrent.futures import Future, ThreadPoolExecutor, as_completed
from copy import deepcopy
from hashlib import sha256
from pathlib import Path
from threading import Event, get_ident
from time import monotonic
from typing import Any, Literal, NamedTuple, NotRequired, Protocol, TypedDict, cast

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    PrivateAttr,
    ValidationInfo,
    field_validator,
    model_validator,
)

from domain_packs.finance_ashare import prompt_templates as prompts
from domain_packs.finance_ashare.subagents import reader_hints
from domain_packs.finance_ashare.subagents.report_scope import (
    parse_report_scope,
    symbol_identity,
)
from domain_packs.finance_ashare.subagents.uzi_agent_roleplay import (
    LATEST_UZI_SOURCE_COMMIT,
)
from domain_packs.finance_ashare.subagents.uzi_input_views import (
    DEFAULT_PROMPT_VIEW_MAX_CHARACTERS,
    UziInputBudgetExceeded,
)
from domain_packs.finance_ashare.subagents.uzi_llm_support import (
    EXHAUSTED_MODEL_FAILURES,
    UziFactualEvidenceValidationError,
    UziQualitativeValidationError,
    model_failure_record,
    parse_uzi_structured,
    resolve_uzi_llm_worker_count,
    submit_uzi_stage,
)
from domain_packs.finance_ashare.subagents.uzi_native_agent_protocol import (
    native_factcheck_protocol,
)
from domain_packs.finance_ashare.subagents.uzi_stage_progress import (
    failed_stage_next_action,
    notify_stage_progress,
)
from research_system.runtime.event_store import record_runtime_failure
from research_system.runtime.providers.errors import LLMProviderError
from research_system.runtime.providers.frozen_documents import FrozenDocuments

from .uzi_evidence_bindings import bind_citation, citation_validation_context

_LOGGER = logging.getLogger("uvicorn.error")
_QUALITATIVE_STAGE_CACHE_SCHEMA_VERSION = "uzi-3.9.4-qualitative-stage-v9-bound-citations"

# Shared by report research and data-center research; this explains provenance
# without introducing a new validator or a verbatim-quote research contract.
QUALITATIVE_SOURCE_ATTRIBUTION_RULES = prompts.TEMPLATES["source_attribution"]

_DIMENSION_TYPES: dict[str, tuple[str, ...]] = {
    "3_macro": ("macro",),
    "13_policy": ("policy",),
    "7_industry": ("industry",),
    "15_events": ("events",),
    "8_materials": ("materials",),
    "9_futures": ("futures",),
}
COMPANY_CONTEXT_TYPES = {
    "market", "fundamental", "financial", "peers", "chain", "research",
    "valuation", "governance", "moat",
    *(kind for kinds in _DIMENSION_TYPES.values() for kind in kinds),
}
QUALITATIVE_GROUPS: tuple[tuple[str, tuple[str, str]], ...] = (
    ("A · Macro-Policy", ("3_macro", "13_policy")),
    ("B · Industry-Events", ("7_industry", "15_events")),
    ("C · Cost-Transmission", ("8_materials", "9_futures")),
)
class QualitativeEvidence(BaseModel):
    model_config = ConfigDict(extra="forbid")

    source: str = Field(min_length=1)
    url: str | None = Field(default=None, min_length=8)
    finding: str = Field(min_length=1)
    retrieved_at: str | None = None
    evidence_id: str | None = Field(default=None, min_length=1, max_length=200)

    @model_validator(mode="before")
    @classmethod
    def bind_archive(cls, value: Any, info: ValidationInfo) -> Any:
        # Persisted, already bound output is validated without a context by the
        # cache/schema readers; new SDK output receives the exact frozen set.
        return bind_citation(value, info.context) if info.context is not None else value

    @field_validator("url")
    @classmethod
    def validate_url(cls, value: str | None) -> str | None:
        if value is not None and not value.startswith(("http://", "https://")):
            raise ValueError("evidence URL must be HTTP(S)")
        return value

    @model_validator(mode="after")
    def validate_disclosed_unknown(self) -> QualitativeEvidence:
        if self.source.strip().lower() == "unknown":
            # Native task2.5 explicitly permits absent public facts to be
            # disclosed. Do not invent a URL or retrieval date for an absence.
            # Native task2.5 requires an explanation, not a host vocabulary.
            # Structural acceptance does not verify its semantic quality or
            # make a URL-less disclosure count as factual evidence.
            if not self.finding.strip():
                raise ValueError("unknown evidence must explicitly explain the missing fact")
        # Native Task 2.5 requires URL and finding, but retrieved_at appears
        # only in its examples, not its field constraints. Archive/PIT checks
        # validate the underlying fixed source independently of this display
        # metadata; never invent an observation date to satisfy a local gate.
        elif self.url is None or not self.finding.strip():
            raise UziFactualEvidenceValidationError(missing_fields=tuple(
                field for field, missing in (
                    ("url", self.url is None),
                    ("finding", not self.finding.strip()),
                ) if missing
            ))
        return self


class QualitativeAssociation(BaseModel):
    model_config = ConfigDict(extra="forbid")

    link_to: str = Field(min_length=1)
    chain_id: str = Field(min_length=1)
    causal_chain: str = Field(min_length=1)
    estimated_impact: str = Field(min_length=1)

    @field_validator("causal_chain", "estimated_impact")
    @classmethod
    def validate_nonempty_text(cls, value: str) -> str:
        # Task 2.5 requires substantive content, not host character quotas.
        # Nonempty structure alone does not establish its semantic quality.
        if not value.strip():
            raise ValueError("qualitative association text must be nonempty")
        return value


class QualitativeDimension(BaseModel):
    model_config = ConfigDict(extra="forbid")

    dimension_id: Literal["3_macro", "13_policy", "7_industry", "15_events", "8_materials", "9_futures"]
    evidence: list[QualitativeEvidence] = Field(min_length=2)
    associations: list[QualitativeAssociation] = Field(default_factory=list)
    conclusion: str = Field(min_length=1)

    @field_validator("conclusion")
    @classmethod
    def validate_nonempty_conclusion(cls, value: str) -> str:
        if not value.strip():
            raise ValueError("qualitative conclusion must be nonempty")
        return value


class QualitativeGroupResult(BaseModel):
    model_config = ConfigDict(extra="forbid")
    _frozen_read_audit: dict[str, object] = PrivateAttr(default_factory=dict)
    _citation_binding_audit: list[dict[str, object]] = PrivateAttr(default_factory=list)

    agent_reviewed: Literal[True]
    group_label: str = Field(min_length=1)
    dimensions: list[QualitativeDimension] = Field(min_length=2, max_length=2)


def _telemetry_digest(value: Any) -> str:
    if isinstance(value, str):
        raw = value.encode("utf-8")
    else:
        raw = json.dumps(
            value, ensure_ascii=False, sort_keys=True, separators=(",", ":")
        ).encode("utf-8")
    return sha256(raw).hexdigest()


def _log_qualitative_cache_telemetry(
    *,
    symbol: Any,
    as_of_date: Any,
    group_label: str,
    cache_hit: bool,
    cache_path: Path | None,
    system_prompt: str,
    user_prompt: str,
    system_prompt_hash: str,
    company_context_hash: str,
    dim_hashes: dict[str, str],
) -> None:
    payload = {
        "symbol": str(symbol or ""),
        "as_of_date": str(as_of_date or ""),
        "group_label": group_label,
        "cache_hit": bool(cache_hit),
        "full_prompt_hash": (
            cache_path.stem
            if cache_path is not None
            else _telemetry_digest({"system_prompt": system_prompt, "user_prompt": user_prompt})
        ),
        "system_prompt_hash": system_prompt_hash,
        "user_prompt_hash": _telemetry_digest(user_prompt),
        "company_context_hash": company_context_hash,
        "dim_hashes": dim_hashes,
    }
    _LOGGER.info(
        "UZI_QUALITATIVE_CACHE_TELEMETRY %s",
        json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":")),
    )


_Progress = Callable[[dict[str, object]], object]
_Profile = Literal["lite", "medium", "deep"]


class _GroupRequest(NamedTuple):
    label: str
    dimensions: tuple[str, str]
    user_prompt: str
    cache_path: Path | None


class _DetailedRejection(Protocol):
    detail: object


class _DimensionReport(TypedDict):
    dimension_id: str
    conclusion: str
    evidence: list[dict[str, str | None]]
    disclosures: list[dict[str, str | None]]
    associations: list[dict[str, str]]


class _EvidenceRecord(TypedDict):
    url: str
    source: str
    title: str
    finding: str
    content_hash: str
    content_ref: str
    evidence_mode: str


class _ArchiveMetadata(TypedDict):
    evidence_id: object
    provider: object
    published_at: object
    observed_at: object
    grade: object
    content_scope: NotRequired[str]
    full_document_reading_claimed: NotRequired[bool]
    text_extraction: NotRequired[dict[str, object]]
    representation_view: NotRequired[dict[str, object]]


class _ArchiveRecord(_EvidenceRecord, _ArchiveMetadata):
    archive_bindings: list[dict[str, object]]


class _DimensionContext(TypedDict):
    snapshot_types: list[str]
    allowed_urls: list[str]
    evidence_records: list[_EvidenceRecord]
    snapshots: list[dict[str, object]]
    prompt_view: dict[str, object]


class _TextCandidate(NamedTuple):
    row_index: int
    ref_index: int
    ref: dict[str, Any]
    binding: dict[str, object] | None


def apply_qualitative_deep_dive(
    deep_analysis: dict[str, Any],
    *,
    snapshot_rows: Iterable[object],
    llm_provider: Any | None,
    cancellation: Event | None = None,
    progress_callback: _Progress | None = None,
    analysis_cycle: int | None = None,
    repair_feedback: list[str] | None = None,
    research_profile: Literal["lite", "medium", "deep"] = "deep",
    previous_failures: Sequence[Mapping[str, object]] | None = None,
) -> dict[str, Any]:
    result = deepcopy(deep_analysis)
    provider_available = llm_provider is not None and bool(getattr(llm_provider, "available", True))
    use_reader = getattr(llm_provider, "supports_frozen_reading", False) is True
    scoped_rows, company_context, stock_documents = fixed_report_inputs(
        snapshot_rows, deep_analysis, bounded_view=not use_reader,
    )
    evidence_bundle = {
        dimension: build_dimension_context(scoped_rows, dimension, stock_documents=stock_documents,
                                      include_prompt_snapshots=not use_reader)
        for dimension in _DIMENSION_TYPES
    }
    validation_context = citation_validation_context(evidence_bundle, stock_documents)
    corpus = None
    if use_reader:
        from .uzi_frozen_research import READER_INSTRUCTIONS, research_documents
        corpus = research_documents(scoped_rows, company_context, stock_documents, evidence_bundle)
    wave = _QualitativeWave(llm_provider, evidence_bundle, progress_callback, analysis_cycle)
    if not provider_available:
        wave.errors.append("agent_os_llm_provider_unavailable")
        return wave.gap(result, "required_but_unavailable", {}, [])
    system_prompt = prompts.TEMPLATES["research_system"].format(
        attribution=QUALITATIVE_SOURCE_ATTRIBUTION_RULES,
        commit=LATEST_UZI_SOURCE_COMMIT,
        evidence=prompts.TEMPLATES["research_reader"].format(
            instructions=READER_INSTRUCTIONS,
            identity=json.dumps(corpus.identity, sort_keys=True),
            hints=compact_frozen_reader_hints(corpus, evidence_bundle),
        )
        if corpus is not None
        else prompts.TEMPLATES["research_inline"].format(
            context=json.dumps(
                company_context,
                ensure_ascii=False,
                sort_keys=True,
                separators=(",", ":"),
            ),
            documents=json.dumps(
                stock_documents,
                ensure_ascii=False,
                sort_keys=True,
                separators=(",", ":"),
            ),
            evidence=json.dumps(
                evidence_bundle,
                ensure_ascii=False,
                sort_keys=True,
                separators=(",", ":"),
            ),
        ),
    )
    pending = wave.prepare(
        system_prompt, company_context, deep_analysis, repair_feedback,
        previous_failures if previous_failures is not None else (),
    )
    wave.evaluate(pending, system_prompt, research_profile, corpus, validation_context, cancellation)
    return wave.publish(result, deep_analysis)


def _parse_analysis_labels(analysis: dict[str, Any], field: Literal["data_gap", "risk_flags"]) -> list[str]:
    values = analysis.get(field)
    return list(values) if values else []


class _QualitativeWave:
    """One cycle of group requests sharing the same frozen evidence and progress."""

    def __init__(
        self, llm_provider: object, evidence_bundle: dict[str, _DimensionContext],
        progress_callback: _Progress | None, analysis_cycle: int | None,
    ) -> None:
        self.llm_provider = llm_provider
        self.evidence_bundle = evidence_bundle
        self.progress_callback = progress_callback
        self.analysis_cycle = analysis_cycle
        self.completed: list[QualitativeGroupResult] = []
        self.read_audits: dict[str, dict[str, object]] = {}
        self.binding_audits: dict[str, list[dict[str, object]]] = {}
        self.pending_evidence: list[dict[str, str]] = []
        self.errors: list[str] = []
        self.failure_records: list[dict[str, object]] = []

    def prepare(
        self, system_prompt: str, company_context: dict[str, object], deep_analysis: dict[str, object],
        repair_feedback: list[str] | None, previous_failures: Sequence[Mapping[str, object]],
    ) -> list[_GroupRequest]:
        pending: list[_GroupRequest] = []
        telemetry_symbol = company_context.get("symbol") or deep_analysis.get("symbol") or deep_analysis.get("ticker")
        telemetry_as_of = company_context.get("as_of_date") or deep_analysis.get("as_of_date")
        telemetry_sys_hash = _telemetry_digest(system_prompt)
        telemetry_ctx_hash = _telemetry_digest(company_context)
        telemetry_dim_hashes = {
            dim: _telemetry_digest(self.evidence_bundle[dim])
            for dim in _DIMENSION_TYPES
        }
        for label, dimensions in QUALITATIVE_GROUPS:
            if self._blocked(label, previous_failures):
                continue
            request, canonical = self._plan_request(label, dimensions, system_prompt, repair_feedback)
            cached = self._read_group(request)
            _log_qualitative_cache_telemetry(
                symbol=telemetry_symbol, as_of_date=telemetry_as_of, group_label=label,
                cache_hit=cached is not None, cache_path=request.cache_path,
                system_prompt=system_prompt, user_prompt=canonical,
                system_prompt_hash=telemetry_sys_hash, company_context_hash=telemetry_ctx_hash,
                dim_hashes=telemetry_dim_hashes,
            )
            if cached is None:
                pending.append(request)
            else:
                self._restore(label, cached)
        return pending

    def _blocked(self, label: str, previous_failures: Sequence[Mapping[str, object]]) -> bool:
        prior = [row for row in previous_failures if row.get("stage") == f"qualitative_{label}"]
        blocked = next((row for row in prior if row.get("kind") in {*EXHAUSTED_MODEL_FAILURES, "source_gap"}), None)
        if blocked:
            # Preserve the original model failure alongside the input cause.
            # The first attempt is never skipped: this requires prior failure.
            self.failure_records.extend(dict(row) for row in prior)
            reason = "collect_data:new_manifest_required" if blocked["kind"] == "source_gap" else "stage_budget_already_exhausted"
            self.errors.append(f"{label}:{blocked['kind']}:{reason}")
            return True
        return False

    def _plan_request(
        self, label: str, dimensions: tuple[str, str], system_prompt: str,
        repair_feedback: list[str] | None,
    ) -> tuple[_GroupRequest, str]:
        canonical_user_prompt = build_group_user_prompt(
            group_label=label,
            dimensions=dimensions,
            evidence_bundle=self.evidence_bundle,
            shared_evidence=True,
        )
        user_prompt = build_group_user_prompt(
            group_label=label,
            dimensions=dimensions,
            evidence_bundle=self.evidence_bundle,
            repair_feedback=_group_repair_feedback(label, repair_feedback),
            shared_evidence=True,
        )
        # Validate every planned request before dispatching the parallel wave.
        # Do not silently truncate an archive to fit, including during repair.
        check_qualitative_prompt_budget(system_prompt, canonical_user_prompt)
        check_qualitative_prompt_budget(system_prompt, user_prompt)
        cache_path = _qualitative_stage_cache_path(
            self.llm_provider,
            group_label=label,
            system_prompt=system_prompt,
            user_prompt=canonical_user_prompt,
        )
        return _GroupRequest(label, dimensions, user_prompt, cache_path), canonical_user_prompt

    def _read_group(self, request: _GroupRequest) -> QualitativeGroupResult | None:
        cached = _load_qualitative_stage_cache(request.cache_path)
        if cached is None:
            return None
        try:
            validate_group(cached, request.dimensions, self.evidence_bundle)
            if not _group_citations_complete(cached):
                raise ValueError("cached qualitative output has incomplete citations")
        except ValueError as exc:
            _discard_qualitative_stage_cache(request.cache_path, exc)
            cached = None
        return cached

    def _restore(self, label: str, cached: QualitativeGroupResult) -> None:
        self.completed.append(cached)
        self.binding_audits[label] = cached._citation_binding_audit
        if cached._frozen_read_audit:
            self.read_audits[label] = {**cached._frozen_read_audit, "cache_hit": True}
        _LOGGER.info("UZI qualitative stage cache hit: group=%s", label)
        _notify_qualitative_progress(
            self.progress_callback,
            analysis_cycle=self.analysis_cycle,
            completed=len(self.completed),
            group_label=label,
            cache_hit=True,
        )

    def evaluate(
        self, pending_groups: list[_GroupRequest], system_prompt: str, research_profile: _Profile,
        corpus: FrozenDocuments | None, validation_context: dict[str, object],
        cancellation: Event | None,
    ) -> None:
        with ThreadPoolExecutor(
            max_workers=resolve_uzi_llm_worker_count(
                self.llm_provider,
                len(pending_groups),
                ceiling=3,
            ),
            thread_name_prefix="uzi-qualitative",
        ) as pool:
            futures: dict[Future[QualitativeGroupResult], _GroupRequest] = {
                submit_uzi_stage(pool,
                    _evaluate_group,
                    self.llm_provider,
                    system_prompt=system_prompt,
                    group_label=request.label,
                    dimensions=request.dimensions,
                    evidence_bundle=self.evidence_bundle,
                    user_prompt=request.user_prompt,
                    research_profile=research_profile,
                    frozen_corpus=corpus,
                    validation_context=validation_context,
                ): request
                for request in pending_groups
            }
            for future in as_completed(futures):
                if cancellation is not None and cancellation.is_set():
                    for pending in futures:
                        pending.cancel()
                    raise RuntimeError("qualitative_deep_dive_cancelled")
                request = futures[future]
                try:
                    self._accept(future.result(), request)
                except Exception as exc:  # noqa: BLE001 - A single group has its own retry and evidence record.
                    record_runtime_failure("uzi.qualitative_group", exc)
                    self._reject(request.label, exc)

    def _accept(
        self, group: QualitativeGroupResult, request: _GroupRequest,
    ) -> None:
        label, expected_dimensions, _, cache_path = request
        if group._frozen_read_audit:
            self.read_audits[label] = group._frozen_read_audit
        from research_system.market_data.research_requests import (
            pending_source_requests,
        )
        self.pending_evidence.extend(pending_source_requests(group, self.evidence_bundle))
        validate_group(group, expected_dimensions, self.evidence_bundle)
        self.completed.append(group)
        self.binding_audits[label] = group._citation_binding_audit
        # Honest unknowns are valid partial output, not a successful
        # research cache entry. Otherwise a repair only rereads the
        # same incomplete response without ever calling the Agent.
        if _group_citations_complete(group):
            _write_qualitative_stage_cache(cache_path, group)
        _notify_qualitative_progress(
            self.progress_callback,
            analysis_cycle=self.analysis_cycle,
            completed=len(self.completed),
            group_label=label,
            cache_hit=False,
        )

    def _reject(self, label: str, exc: Exception) -> None:
        # Group rejections can also originate in the external reader or provider.
        if audit := getattr(exc, "frozen_read_audit", None):
            self.read_audits[label] = audit
        failure = model_failure_record(exc, stage=f"qualitative_{label}")
        self.failure_records.append(failure)
        detail_suffix = (
            f" detail={cast(_DetailedRejection, exc).detail}"
            if getattr(exc, "detail", None)
            else ""
        )
        error = (
            f"{label}:{failure['error_type']}:{failure['kind']} "
            f"fields={failure.get('validation_fields', [])} "
            f"reasons={failure.get('validation_reasons', [])}"
            f"{detail_suffix}"
        )
        self.errors.append(error)
        _LOGGER.warning(
            "UZI qualitative group rejected: group=%s completed_groups=%d error=%s",
            label,
            len(self.completed),
            error,
        )
        _notify_qualitative_rejection(
            self.progress_callback,
            analysis_cycle=self.analysis_cycle,
            completed=len(self.completed),
            group_label=label,
            failure=failure,
        )

    def _project_dimensions(self) -> dict[str, _DimensionReport]:
        # Binding IDs belong to the execution audit only.
        dimensions: dict[str, _DimensionReport] = {
            dimension.dimension_id: cast(_DimensionReport, dimension.model_dump(
                mode="json", exclude={"evidence": {"__all__": {"evidence_id"}}},
            ))
            for group in self.completed
            for dimension in group.dimensions
        }
        for dimension, row in dimensions.items():
            # This is an output check, after the Agent has attempted the task.
            # Native evidence entries each require a URL. Keep honest URL-less
            # unknowns separately; they cannot pad the two-citation requirement.
            # The same frozen URL can support different findings, including one
            # that discloses an unknown source/field in that actual document.
            row["disclosures"] = [evidence for evidence in row["evidence"] if not evidence.get("url")]
            row["evidence"] = [evidence for evidence in row["evidence"] if evidence.get("url")]
            grounded_count = len(row["evidence"])
            if grounded_count == 0:
                self.errors.append(f"{dimension}:no_grounded_citation_after_analysis")
            elif grounded_count < 2:
                self.errors.append(f"{dimension}:grounded_citations_below_two_after_analysis:{grounded_count}")
            if grounded_count < 2 and self.evidence_bundle[dimension]["allowed_urls"]:
                label = next(label for label, members in QUALITATIVE_GROUPS if dimension in members)
                self.failure_records.append({
                    "stage": f"qualitative_{label}",
                    "kind": "agent_content_invalid",
                    "error_type": "QualitativeCitationIncomplete",
                    "validation_fields": [f"{dimension}.evidence"],
                    "validation_reasons": [{"field": f"{dimension}.evidence", "code": "qualitative_citations_incomplete"}],
                })
        return dimensions

    def publish(self, result: dict[str, Any], deep_analysis: dict[str, object]) -> dict[str, Any]:
        dimensions = self._project_dimensions()
        expected = set(_DIMENSION_TYPES)
        association_count = sum(len(row["associations"]) for row in dimensions.values())
        if self.errors or set(dimensions) != expected or association_count < 3:
            missing = sorted(expected - set(dimensions))
            if missing:
                self.errors.append("missing_dimensions:" + ",".join(missing))
            if association_count < 3:
                self.errors.append(f"cross_domain_associations_below_three:{association_count}")
            failures = _with_frozen_input_failures(self.failure_records, self.evidence_bundle)
            return self.gap(result, "incomplete", dimensions, failures)

        result["agent_reviewed"] = True
        result["qualitative_deep_dive"] = dimensions
        result["qualitative_agent_execution"] = {
            "required": True,
            "status": "completed",
            "agent_reviewed": True,
            "source_commit": LATEST_UZI_SOURCE_COMMIT,
            "group_count": 3,
            "completed_group_count": 3,
            "evidence_count": sum(len(row["evidence"]) for row in dimensions.values()),
            "association_count": association_count,
            "input_gaps": _input_evidence_gaps(self.evidence_bundle),
            "unknown_evidence_count": sum(
                str(evidence["source"]).strip().lower() == "unknown"
                for row in dimensions.values() for evidence in [*row["evidence"], *row["disclosures"]]
            ),
            "errors": [],
            "frozen_read_audits": self.read_audits,
            "citation_binding_audits": self.binding_audits,
        }
        remaining_gaps = [
            gap
            for gap in _parse_analysis_labels(result, "data_gap")
            if gap != "qualitative_deep_dive_required"
        ]
        base_status = str(deep_analysis.get("quality_status") or deep_analysis.get("status") or "").strip()
        if base_status == "data_gap":
            result["quality_status"] = "data_gap"
        elif base_status == "assumption_only" and not remaining_gaps:
            result["quality_status"] = "assumption_only"
        elif base_status == "degraded" or remaining_gaps or result["qualitative_agent_execution"]["unknown_evidence_count"]:
            result["quality_status"] = "degraded"
        else:
            result["quality_status"] = "available"
        result["data_gap"] = remaining_gaps
        result["risk_flags"] = [flag for flag in _parse_analysis_labels(result, "risk_flags") if flag != "qualitative_deep_dive_incomplete"]
        return result

    def gap(
        self, result: dict[str, Any], status: str, partial_dimensions: dict[str, _DimensionReport],
        failures: list[dict[str, object]],
    ) -> dict[str, Any]:
        gaps = _parse_analysis_labels(result, "data_gap")
        if "qualitative_deep_dive_required" not in gaps:
            gaps.append("qualitative_deep_dive_required")
        result["agent_reviewed"] = False
        result["quality_status"] = "data_gap"
        result["data_gap"] = gaps
        result["qualitative_deep_dive"] = dict(partial_dimensions)
        result["qualitative_agent_execution"] = {
            "required": True,
            "status": status,
            "agent_reviewed": False,
            "source_commit": LATEST_UZI_SOURCE_COMMIT,
            "group_count": 3,
            "completed_group_count": len(self.completed),
            "evidence_count": sum(len(row["evidence"]) for row in partial_dimensions.values()),
            "input_source_count": sum(len(context["allowed_urls"]) for context in self.evidence_bundle.values()),
            "association_count": sum(len(row["associations"]) for row in partial_dimensions.values()),
            "input_gaps": _input_evidence_gaps(self.evidence_bundle),
            "errors": self.errors,
            "failure_records": list(failures),
            "frozen_read_audits": self.read_audits,
            "citation_binding_audits": self.binding_audits,
            "pending_evidence": self.pending_evidence,
        }
        result["risk_flags"] = list(dict.fromkeys([*_parse_analysis_labels(result, "risk_flags"), "qualitative_deep_dive_incomplete"]))
        return result


def check_qualitative_prompt_budget(system_prompt: str, user_prompt: str) -> None:
    if len(system_prompt) + len(user_prompt) > DEFAULT_PROMPT_VIEW_MAX_CHARACTERS:
        raise UziInputBudgetExceeded(
            "input_budget_exceeded: qualitative request exceeds "
            f"{DEFAULT_PROMPT_VIEW_MAX_CHARACTERS} characters; frozen archive was not truncated"
        )


class _ReaderOptions(TypedDict, total=False):
    frozen_corpus: FrozenDocuments


def _evaluate_group(
    provider: Any,
    *,
    system_prompt: str,
    group_label: str,
    dimensions: tuple[str, str],
    evidence_bundle: dict[str, _DimensionContext],
    user_prompt: str | None = None,
    research_profile: _Profile = "deep",
    frozen_corpus: FrozenDocuments | None = None,
    validation_context: dict[str, object] | None = None,
) -> QualitativeGroupResult:
    user_prompt = user_prompt or build_group_user_prompt(
        group_label=group_label,
        dimensions=dimensions,
        evidence_bundle=evidence_bundle,
    )
    check_qualitative_prompt_budget(system_prompt, user_prompt)
    started_at = monotonic()
    _LOGGER.info(
        "UZI qualitative stage started: group=%s dimensions=%s prompt_chars=%d",
        group_label,
        ",".join(dimensions),
        len(system_prompt) + len(user_prompt),
    )
    try:
        local_context = {
            **(validation_context if validation_context is not None else citation_validation_context(evidence_bundle)),
            "citation_binding_audit": [],
        }
        options: _ReaderOptions = {"frozen_corpus": frozen_corpus} if frozen_corpus is not None else {}
        result: QualitativeGroupResult = parse_uzi_structured(
            provider,
            system_prompt=system_prompt,
            user_prompt=user_prompt,
            schema=QualitativeGroupResult,
            validation_context=local_context,
            temperature=0.1,
            research_profile=research_profile,
            uzi_stage=f"qualitative_{group_label}",
            **options,
        )
        metadata = getattr(provider, "last_call_metadata", {})
        result._frozen_read_audit = metadata.get("frozen_read_audit", {}) if isinstance(metadata, dict) else {}
        result._citation_binding_audit = local_context["citation_binding_audit"]
    except (LLMProviderError, OSError, RuntimeError, ValueError, TypeError, LookupError) as exc:  # Attach frozen-read audit data to the model or validation failure.
        metadata = getattr(provider, "last_call_metadata", {})
        if isinstance(metadata, dict) and metadata.get("frozen_read_audit"):
            exc.frozen_read_audit = metadata["frozen_read_audit"]
        _LOGGER.warning(
            "UZI qualitative stage failed: group=%s dimensions=%s elapsed=%.1fs failure=%s",
            group_label,
            ",".join(dimensions),
            monotonic() - started_at,
            model_failure_record(exc, stage=f"qualitative_{group_label}"),
        )
        raise
    _LOGGER.info(
        "UZI qualitative stage completed: group=%s dimensions=%s elapsed=%.1fs",
        group_label,
        ",".join(dimensions),
        monotonic() - started_at,
    )
    return result


def compact_frozen_reader_hints(
    corpus: FrozenDocuments,
    evidence_bundle: Mapping[str, _DimensionContext],
    *,
    max_catalog_chars: int = 16000,
    max_urls_chars: int = 4000,
    max_inline_docs_chars: int = 3200,
) -> str:
    """Build bounded prioritized catalog, allowed-URL, and inline short-doc hints."""

    catalog = sorted(cast(Sequence[reader_hints.CatalogEntry], corpus._catalog), key=reader_hints.catalog_priority)
    urls = {dim: bundle["allowed_urls"] for dim, bundle in evidence_bundle.items()}
    return prompts.TEMPLATES["catalog"].format(
        catalog=reader_hints.encode_catalog(catalog, max_catalog_chars),
        urls=reader_hints.encode_allowed_urls(urls, max_urls_chars),
        inline=reader_hints.inline_documents(catalog, corpus._bodies, max_inline_docs_chars),
    )


def build_group_user_prompt(
    *,
    group_label: str,
    dimensions: tuple[str, str],
    evidence_bundle: Mapping[str, object],
    repair_feedback: list[str] | None = None,
    workflow: Literal["report", "data_center"] = "report",
    shared_evidence: bool = False,
) -> str:
    # The pinned manual owns the questions, source-discovery instructions and
    # causal-chain requirements. Do not replace it with a host-written précis.
    protocol = (
        Path(__file__).resolve().parents[1]
        / "vendor/uzi_3_9_2/skill/references/task2.5-qualitative-deep-dive.md"
    ).read_text(encoding="utf-8")
    repair_instruction = ""
    if repair_feedback:
        repair_instruction = prompts.TEMPLATES["research_repair"].format(
            feedback=json.dumps(
                repair_feedback, ensure_ascii=False, separators=(",", ":")
            ),
        )
    return prompts.TEMPLATES["research_user"].format(
        group=group_label,
        # Data-center responses nest research alongside separate fact proposals.
        scope="research.dimensions " if workflow == "data_center" else "",
        dimensions=list(dimensions),
        question=prompts.GROUP_QUESTIONS[group_label],
        repair=repair_instruction,
        protocol=protocol,
        facts=native_factcheck_protocol(),
        # Report groups already have the six dimensions in their system prefix.
        evidence=prompts.TEMPLATES["shared_evidence"].format(
            reference=json.dumps(
                {
                    "container": "FROZEN_EVIDENCE_BUNDLE",
                    "dimensions": list(dimensions),
                },
                ensure_ascii=False,
                sort_keys=True,
            ),
        )
        if shared_evidence
        else prompts.TEMPLATES["group_evidence"].format(
            evidence=json.dumps(
                {key: evidence_bundle[key] for key in dimensions},
                ensure_ascii=False,
                sort_keys=True,
            ),
        ),
    )


def _group_repair_feedback(
    group_label: str,
    repair_feedback: list[str] | None,
) -> list[str]:
    """Keep UZI recovery feedback scoped to the group that actually failed."""

    if not repair_feedback:
        return []
    scoped = [
        str(error)[:900]
        for error in repair_feedback
        if str(error).startswith(f"{group_label}:")
    ]
    return list(dict.fromkeys(scoped))[-8:]


def _qualitative_stage_cache_path(
    provider: Any,
    *,
    group_label: str,
    system_prompt: str,
    user_prompt: str,
) -> Path | None:
    settings = getattr(provider, "settings", None)
    workspace_root = getattr(settings, "workspace_root", None)
    if workspace_root is None:
        return None
    identity = {
        "schema_version": _QUALITATIVE_STAGE_CACHE_SCHEMA_VERSION,
        "uzi_source_commit": LATEST_UZI_SOURCE_COMMIT,
        "group_label": group_label,
        "model_provider": str(getattr(settings, "provider_name", "")),
        "model": str(getattr(settings, "default_model", "")),
        "reasoning_effort": str(getattr(settings, "codex_reasoning_effort", "")),
        "system_prompt": system_prompt,
        "user_prompt": user_prompt,
    }
    encoded = json.dumps(
        identity,
        ensure_ascii=False,
        separators=(",", ":"),
        sort_keys=True,
    ).encode("utf-8")
    digest = sha256(encoded).hexdigest()
    return Path(workspace_root) / "cache" / "uzi_qualitative_stages" / f"{digest}.json"


def _load_qualitative_stage_cache(path: Path | None) -> QualitativeGroupResult | None:
    if path is None or not path.exists():
        return None
    try:
        envelope = json.loads(path.read_text(encoding="utf-8"))
        if envelope.get("schema_version") != _QUALITATIVE_STAGE_CACHE_SCHEMA_VERSION:
            return None
        result = QualitativeGroupResult.model_validate(envelope.get("payload"))
        result._frozen_read_audit = envelope.get("frozen_read_audit") or {}
        result._citation_binding_audit = envelope.get("citation_binding_audit") or []
        return result
    except (OSError, ValueError, TypeError, AttributeError, RecursionError) as exc:  # Only unreadable or malformed cache records can be discarded here.
        _discard_qualitative_stage_cache(path, exc)
        return None


def _discard_qualitative_stage_cache(path: Path | None, exc: Exception) -> None:
    _LOGGER.warning(
        "Ignoring invalid UZI qualitative stage cache: failure=%s",
        model_failure_record(exc, stage="qualitative_cache"),
    )
    if path is None:
        return
    try:
        path.unlink(missing_ok=True)
    except OSError as cleanup_error:
        record_runtime_failure("uzi.qualitative_cache_cleanup", cleanup_error)


def _write_qualitative_stage_cache(
    path: Path | None,
    payload: QualitativeGroupResult,
) -> None:
    if path is None:
        return
    envelope = {
        "schema_version": _QUALITATIVE_STAGE_CACHE_SCHEMA_VERSION,
        "payload": payload.model_dump(mode="json"),
        "frozen_read_audit": payload._frozen_read_audit,
        "citation_binding_audit": payload._citation_binding_audit,
    }
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        temporary = path.with_name(f".{path.name}.{get_ident()}.tmp")
        temporary.write_text(
            json.dumps(envelope, ensure_ascii=False, separators=(",", ":")),
            encoding="utf-8",
        )
        temporary.replace(path)
    except OSError as exc:
        _LOGGER.warning(
            "Unable to persist UZI qualitative stage cache: error_type=%s",
            exc.__class__.__name__,
        )


def _notify_qualitative_progress(
    progress_callback: _Progress | None,
    *,
    analysis_cycle: int | None,
    completed: int,
    group_label: str,
    cache_hit: bool,
) -> None:
    if not callable(progress_callback):
        return
    cycle = int(analysis_cycle or 1)
    verb = "已恢复" if cache_hit else "已完成"
    notify_stage_progress(progress_callback, {
        "current_action": (
            f"UZI 第 {cycle} 轮：六维定性研究 {completed}/3，"
            f"{verb} {group_label}"
        ),
        "next_action": "继续剩余研究组；研究完成后交给后续评委与综合研判",
        "progress_percent": round(completed / 3 * 100),
        "progress_scope": "qualitative_groups",
        "completed_stages": completed,
        "stage_phase": "validated",
        "stage": "qualitative_deep_dive",
        "stage_index": completed,
        "stage_total": 3,
        "cycle": cycle,
        "cache_hit": cache_hit,
        **({"cache_reason": "content_profile_source_prompt_match"} if cache_hit else {}),
    })


def _notify_qualitative_rejection(
    progress_callback: _Progress | None,
    *,
    analysis_cycle: int | None,
    completed: int,
    group_label: str,
    failure: Mapping[str, object],
) -> None:
    if not callable(progress_callback):
        return
    cycle = int(analysis_cycle or 1)
    notify_stage_progress(progress_callback, {
        "current_action": (
            f"UZI 第 {cycle} 轮：{group_label} 未通过执行或证据校验，"
            f"已保留 {completed}/3 个通过组"
        ),
        "next_action": failed_stage_next_action(failure),
        "progress_percent": round(completed / 3 * 100),
        "progress_scope": "qualitative_groups",
        "completed_stages": completed,
        "stage_phase": "failed",
        "stage": "qualitative_deep_dive_repair",
        "stage_index": completed,
        "stage_total": 3,
        "cycle": cycle,
        "cache_hit": False,
    })


def fixed_report_inputs(
    rows: Iterable[object], deep_analysis: Mapping[str, object], *, bounded_view: bool = True,
) -> tuple[list[dict[str, object]], dict[str, object], list[_ArchiveRecord]]:
    """Read-only view of this stock's already materialized inputs, never fetch.

    Legacy unscoped rows retain their dimension-local behavior; they cannot
    establish a stock identity or widen the global stock-document pool.
    """
    from domain_packs.finance_ashare.subagents.uzi_input_views import (
        PROMPT_EVIDENCE_VIEW_VERSION,
        compact_evidence_view,
    )

    scope = parse_report_scope(rows, deep_analysis)
    truncations: list[dict[str, object]] = []
    prompt_rows, shared_transport = _materialized_transport_view(scope.rows)
    context_rows = project_company_snapshots(prompt_rows)
    # The pre-projection hash binds even facts beyond a displayed text prefix
    # or sampled array, plus IDs, content hashes and PIT manifest metadata.
    context = {
        "symbol": scope.symbol, "as_of_date": scope.as_of_date,
        "as_of_date_source": "deep_analysis" if deep_analysis.get("as_of_date") else "fixed_snapshot_metadata",
        "cutoff_at": scope.cutoff_at,
        "cutoff_status": "provided_by_fixed_manifest" if scope.cutoff_at else "exact_cutoff_unavailable_or_conflicting",
        "fixed_input_hash": sha256(json.dumps(scope.rows, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode()).hexdigest(),
        "shared_native_transport": compact_evidence_view(
            shared_transport, max_sequence_items=20, max_text_chars=800,
            path="company_context.shared_native_transport", truncations=truncations,
        ) if bounded_view else shared_transport,
        "snapshots": compact_evidence_view(
            context_rows, max_sequence_items=20, max_text_chars=800,
            path="company_context.snapshots", truncations=truncations,
            # Keep every fixed dimension, including 0_basic regardless of
            # input ordering. Nested series remain bounded and disclosed.
            preserve_sequences_at=frozenset({"company_context.snapshots"}),
        ) if bounded_view else context_rows,
        "prompt_view": {"version": PROMPT_EVIDENCE_VIEW_VERSION, "truncations": truncations,
                        "fact_snapshot_types": sorted(COMPANY_CONTEXT_TYPES),
                        "omission_semantics": "__uzi_prompt_omitted__ is a view omission, not missing source data or a factual claim"},
    }
    # Keep the original rows in fixed_input_hash. A new manifest may retain
    # both an old inline prefix and a verified full representation of the
    # same original PDF; that is provenance, not two independent fact bodies.
    prompt_rows, stock_documents = _document_representation_view(prompt_rows, scope.target)
    documents: dict[tuple[str, str, str], _ArchiveRecord] = {}
    for record in stock_documents:
        key = (record["url"], record["finding"], record["title"])
        previous = documents.get(key)
        if previous is not None:
            # Equal bodies are one document, not one provenance relationship.
            # Preserve every fixed owner/observation instead of silently
            # selecting one acquisition time when deduplicating the body.
            bindings = [*previous["archive_bindings"], *record["archive_bindings"]]
            record["archive_bindings"] = list({
                json.dumps(binding, ensure_ascii=False, sort_keys=True): binding
                for binding in bindings
            }.values())
        documents[key] = record
    return prompt_rows, context, list(documents.values())


def project_company_snapshots(prompt_rows: list[dict[str, object]]) -> list[dict[str, object]]:
    # Native task2.5 needs company/business/financial context, not every
    # holdings map or price tick. Keep every input's identity and PIT metadata
    # but project facts only for relevant fixed dimensions. Archived documents
    # remain shareable regardless of which dimension originally stored them.
    context_rows = []
    for row in prompt_rows:
        item: dict[str, object] = {key: row[key] for key in (
            "snapshot_type", "dimension", "dimension_id", "symbol", "snapshot_id", "content_hash",
            "snapshot_date", "data_period", "published_at", "observed_at", "effective_at",
            "quality_status", "availability_status", "query_manifest", "materialized_transport_view",
        ) if key in row}
        if row.get("snapshot_type") in COMPANY_CONTEXT_TYPES:
            item["facts"] = row.get("facts")
        else:
            item["facts_view_status"] = "outside_company_background_view_not_missing"
        context_rows.append(item)
    return context_rows


def _materialized_transport_view(
    rows: list[dict[str, object]],
) -> tuple[list[dict[str, object]], dict[str, object]]:
    """Share root transport and separate materializer audit from model facts.

    BundleMaterializer has already applied the pinned native projection. Its
    ``facts`` contains that result, plus a full normalized audit copy and root
    transport repeated for every dimension. Do not run a newer projection on
    old inputs or recursively remove similarly named provider fields. Keep
    native errors/recoveries and audit validation, bind the omitted audit by
    hash, and share only exactly equal roots. Conflicting roots stay distinct.
    The caller hashes the *original* scoped rows for cache/input identity.
    """
    projected = []
    shared: dict[str, object] = {}
    for row in rows:
        original = row.get("facts")
        if not isinstance(original, dict):
            projected.append(row)
            continue
        facts = dict(original)
        metadata: dict[str, object] = {"version": "materialized-research-transport-v2"}
        native = facts.get("_uzi_raw_result")
        native_data = native.get("data") if isinstance(native, dict) else None
        data_refs = {}
        if isinstance(native_data, dict):
            for key, value in native_data.items():
                if not isinstance(key, str) or key not in facts or key.startswith("_"):
                    continue
                # JSON equality, not Python equality (True == 1), and only
                # the materializer's top-level duplicate. Never recursively
                # remove provider fields or collapse conflicting versions.
                if json.dumps(facts[key], ensure_ascii=False, sort_keys=True) == json.dumps(
                    value, ensure_ascii=False, sort_keys=True,
                ):
                    data_refs[key] = ["_uzi_raw_result", "data", key]
                    del facts[key]
        if data_refs:
            metadata["native_data_field_refs"] = data_refs
        refs = {}
        for key in ("_uzi_root_fields", "_uzi_top_level_fields"):
            value = facts.get(key)
            if isinstance(value, dict):
                serialized = json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
                digest = sha256(serialized.encode()).hexdigest()
                shared.setdefault(digest, value)
                refs[key] = digest
                del facts[key]
        if refs:
            metadata["native_transport_refs"] = refs
        audit = facts.get("_market_data_audit")
        if isinstance(audit, dict) and "normalized_payload" in audit:
            serialized = json.dumps(audit["normalized_payload"], ensure_ascii=False, sort_keys=True, separators=(",", ":"))
            metadata["normalized_payload"] = {
                "content_hash": sha256(serialized.encode()).hexdigest(),
                "json_characters": len(serialized),
                "status": "retained_in_frozen_input_not_additional_research_facts",
            }
            facts["_market_data_audit"] = {key: value for key, value in audit.items() if key != "normalized_payload"}
        if len(metadata) > 1:
            projected.append({**row, "facts": facts, "materialized_transport_view": metadata})
        else:
            projected.append(row)
    return projected, shared


def _parse_manifest_value(row: Mapping[str, object], key: str) -> object:
    manifest = row.get("query_manifest")
    return cast(Mapping[str, object], manifest).get(key) if manifest else None


def _verified_materialized_text_binding(row: dict[str, object], ref: dict[str, object]) -> dict[str, object] | None:
    """Verify the frozen in-memory body, never discover/reopen a sidecar.

    BundleMaterializer already checks the immutable evidence-key association
    and source file. Its materialized ref carries the exact explicit binding;
    recheck that binding and body here before changing only its prompt view.
    """
    from research_system.market_data.research_archive_text import (
        MAX_EXTRACTED_TEXT_BYTES,
        TEXT_EXTRACTION_VERSION,
    )

    binding = ref.get("text_extraction")
    if not isinstance(binding, dict):
        return None
    archive = _parse_manifest_value(row, "research_archive")
    expected = archive.get("text_extractions", []) if isinstance(archive, dict) else []
    if not isinstance(expected, list) or not any(
        isinstance(item, dict) and isinstance(item.get("evidence_key"), str)
        and item.get("evidence_key") and item.get("binding") == binding for item in expected
    ):
        return None
    content = ref.get("content")
    if not isinstance(content, str) or not content:
        return None
    body = content.encode("utf-8")
    digest = sha256(body).hexdigest()
    source_hash = ref.get("content_hash")
    path = Path(str(binding.get("text_content_ref") or ""))
    if (
        binding.get("version") != TEXT_EXTRACTION_VERSION
        or not isinstance(source_hash, str) or len(source_hash) != 64
        or any(character not in "0123456789abcdef" for character in source_hash)
        or binding.get("source_content_hash") != source_hash
        or binding.get("complete") is not True
        or binding.get("full_document_reading_claimed") is not False
        or binding.get("text_content_hash") != digest
        or type(binding.get("text_utf8_bytes")) is not int
        or not 0 < len(body) <= MAX_EXTRACTED_TEXT_BYTES
        or binding["text_utf8_bytes"] != len(body)
        or type(binding.get("text_characters")) is not int
        or binding["text_characters"] != len(content)
        or not path.is_absolute() or path.name != f"{digest}.txt" or path.parent.name != digest[:2]
    ):
        return None
    return binding


def _document_representation_view(
    rows: list[dict[str, object]], target: tuple[str, str, str] | None,
) -> tuple[list[dict[str, object]], list[_ArchiveRecord]]:
    candidates: dict[tuple[str, str], list[_TextCandidate]] = {}
    documents: dict[tuple[int, int], _ArchiveRecord] = {}
    for row_index, row in enumerate(rows):
        if target is None or symbol_identity(row.get("symbol")) != target:
            continue
        for ref_index, ref, record in _parse_archive_records(row):
            # Preserve the complete materialized text only for the shared collection.
            record["finding"] = str(ref["content"])
            record["content_scope"] = "complete_frozen_materialized_text_not_original_document"
            record["full_document_reading_claimed"] = False
            documents[row_index, ref_index] = record
            if record["url"] == ref.get("url"):
                key = (ref["content_hash"], ref["url"])
                candidates.setdefault(key, []).append(_TextCandidate(
                    row_index, ref_index, ref, _verified_materialized_text_binding(row, ref),
                ))
    projected = list(rows)
    representations: dict[tuple[str, str], tuple[dict[str, object], dict[str, object]]] = {}
    for key, entries in candidates.items():
        bound = [(entry, entry.binding) for entry in entries if entry.binding is not None]
        legacy = [entry for entry in entries if entry.ref.get("text_extraction") is None]
        identities = {json.dumps(
            {name: value for name, value in details.items() if name != "text_content_ref"},
            sort_keys=True, ensure_ascii=False,
        ) for _, details in bound}
        # Do not rank conflicting extractions or hide an unverified version.
        # URL equality is intentionally stricter than source-hash equality;
        # distinct frozen URL relationships remain independently readable.
        if not legacy or len(identities) != 1 or len(bound) + len(legacy) != len(entries):
            continue
        selected, selected_binding = bound[0]
        selected_id = selected.ref.get("id")
        lineage = []
        for row_index, ref_index, ref, binding in entries:
            owner = rows[row_index]
            lineage.append({
                "evidence_id": ref.get("id"), "snapshot_id": owner.get("snapshot_id"),
                "dimension": owner.get("dimension"), "symbol": owner.get("symbol"),
                **{name: ref.get(name) for name in (
                    "url", "title", "provider", "content_hash", "content_ref", "grade",
                    "published_at", "observed_at", "evidence_mode", "proof_basis",
                )},
                "text_sha256": sha256(ref["content"].encode("utf-8")).hexdigest(),
                "text_characters": len(ref["content"]),
                "representation": "explicit_bound_full_text" if binding else "legacy_inline",
            })
            if (row_index, ref_index) == selected[:2]:
                continue
            del documents[row_index, ref_index]
            if projected[row_index] is rows[row_index]:
                projected[row_index] = {**owner, "source_refs": list(cast(Sequence[object], owner["source_refs"]))}
            # Retain the fixed ref and its source relationship, not a second
            # copy of the original's body. No fact or original is overwritten.
            projected_ref = {name: value for name, value in ref.items() if name != "content"}
            projected_ref["content_representation"] = {
                "status": "body_in_shared_bound_full_text_not_missing",
                "selected_evidence_id": selected_id,
                "source_content_hash": key[0],
                "selected_text_sha256": selected_binding["text_content_hash"],
                "original_text_sha256": sha256(ref["content"].encode("utf-8")).hexdigest(),
                "original_text_characters": len(ref["content"]),
            }
            cast(list[object], projected[row_index]["source_refs"])[ref_index] = projected_ref
        representations[key] = (deepcopy(selected_binding), {
            "status": "bound_full_text_replaces_legacy_body_in_prompt_only",
            "fixed_inputs_unchanged": True, "facts_are_not_additional_evidence": True,
            "selected_evidence_id": selected_id, "source_bindings": lineage,
        })
    for record in documents.values():
        representation = representations.get((record["content_hash"], record["url"]))
        if representation is not None:
            record["text_extraction"], record["representation_view"] = representation
    return projected, list(documents.values())


def _parse_archive_records(
    row: Mapping[str, object],
) -> Iterator[tuple[int, dict[str, Any], _ArchiveRecord]]:
    refs = row.get("source_refs")
    if not refs:
        return
    for index, ref in enumerate(cast(Iterable[object], refs)):
        if (
            isinstance(ref, dict)
            and ref.get("type") == "market_data_evidence"
            and ref.get("source_kind") == "research_document"
            and ref.get("content") and ref.get("content_hash") and ref.get("content_ref")
            and ref.get("evidence_mode") in {"contemporaneous_archive", "public_archive_reconstruction"}
            and (not ref.get("symbol") or symbol_identity(ref["symbol"]) == symbol_identity(row.get("symbol")))
        ):
            # Archive proof binds this document, not arbitrary related links
            # nested in its metadata. Each shared document needs its own ref.
            for excerpt in _extract_evidence_records(ref, recursive=False):
                metadata: _ArchiveMetadata = {
                    "evidence_id": ref.get("id"), "provider": ref.get("provider"),
                    "published_at": ref.get("published_at"), "observed_at": ref.get("observed_at"),
                    "grade": ref.get("grade"),
                }
                bindings: list[dict[str, object]] = [{
                    **metadata, "snapshot_id": row.get("snapshot_id"),
                    "dimension": row.get("dimension") or row.get("dimension_id"),
                    "symbol": row.get("symbol"), "url": ref.get("url"),
                    "content_hash": ref.get("content_hash"), "content_ref": ref.get("content_ref"),
                    "evidence_mode": ref.get("evidence_mode"),
                    "text_sha256": sha256(str(ref["content"]).encode()).hexdigest(),
                }]
                record: _ArchiveRecord = {**excerpt, **metadata, "archive_bindings": bindings}
                yield index, ref, record


def build_dimension_context(
    rows: Iterable[object], dimension: str, *, stock_documents: Sequence[_ArchiveRecord] | None = None,
    include_prompt_snapshots: bool = True,
) -> _DimensionContext:
    snapshot_types = set(_DIMENSION_TYPES[dimension])
    selected = [
        row for row in rows
        if isinstance(row, dict) and str(row.get("snapshot_type") or "") in snapshot_types
    ]
    evidence_records: list[_EvidenceRecord] = []
    for row in selected:
        # A URL recovered after the cutoff does not prove what its page said
        # then. Historical materialization supplies verified, frozen excerpts.
        # Do not infer historical mode from today's date: the same manifest
        # must keep the same evidence semantics when replayed tomorrow.
        historical = _parse_manifest_value(row, "pit_mode") == "historical_reconstruction"
        if historical:
            evidence_records.extend(record for _, _, record in _parse_archive_records(row))
        else:
            evidence_records.extend(_extract_evidence_records(row))
    deduped_records = list({(row["url"], row["finding"], row["title"]): row for row in evidence_records}.values())
    # Global reuse applies only to this stock's fixed archived documents, not
    # to every URL/snippet in a neighboring dimension or the same hostname.
    sources = dict.fromkeys(record["url"] for record in deduped_records)
    if stock_documents:
        sources.update(dict.fromkeys(record["url"] for record in stock_documents))
    allowed_urls = list(sources)
    from domain_packs.finance_ashare.subagents.uzi_input_views import (
        PROMPT_EVIDENCE_VIEW_VERSION,
    )
    view_truncations: list[dict[str, object]] = []
    compact_rows: list[dict[str, object]] = [
        {
            "snapshot_type": row.get("snapshot_type"),
            "symbol": row.get("symbol"),
            "snapshot_date": row.get("snapshot_date"),
            "data_period": row.get("data_period"),
            "quality_status": row.get("quality_status"),
            "facts": compact_qualitative_value(row.get("facts"), path=f"snapshots[{index}].facts", truncations=view_truncations),
            "source_refs": compact_qualitative_value(row.get("source_refs"), path=f"snapshots[{index}].source_refs", truncations=view_truncations),
            **({"materialized_transport_view": row["materialized_transport_view"]}
               if "materialized_transport_view" in row else {}),
        }
        for index, row in enumerate(selected if include_prompt_snapshots else [])
    ]
    return {
        "snapshot_types": sorted(snapshot_types),
        "allowed_urls": allowed_urls,
        "evidence_records": deduped_records,
        "snapshots": compact_rows,
        "prompt_view": {
            "version": PROMPT_EVIDENCE_VIEW_VERSION, "truncations": view_truncations,
            "omission_semantics": "__uzi_prompt_omitted__ means outside this view, not missing source data; never cite it as a fact",
            "evidence_records_are_excerpts": True, "maximum_finding_characters": 2000,
            "full_document_reading_claimed": False,
        },
    }


def _extract_evidence_records(value: Any, *, recursive: bool = True) -> list[_EvidenceRecord]:
    records: list[_EvidenceRecord] = []
    if isinstance(value, dict):
        url = str(value.get("url") or value.get("pdf") or value.get("link") or "").strip().rstrip(".,;，。；)")
        if url.startswith(("http://", "https://")):
            title = str(value.get("title") or value.get("text") or "").strip()
            finding = str(
                value.get("finding")
                or value.get("content")
                or value.get("body")
                or value.get("text_excerpt")
                or value.get("snippet")
                or ""
            ).strip()
            if finding or title:
                records.append({
                    "url": url,
                    "source": str(value.get("source_id") or value.get("source") or "artifactboard").strip(),
                    "title": title[:300],
                    "finding": finding[:2_000],
                    "content_hash": str(value.get("content_hash") or ""),
                    "content_ref": str(value.get("content_ref") or ""),
                    "evidence_mode": str(value.get("evidence_mode") or ""),
                })
        if recursive:
            for item in value.values():
                records.extend(_extract_evidence_records(item))
    elif isinstance(value, list):
        for item in value:
            records.extend(_extract_evidence_records(item))
    return records


def compact_qualitative_value(value: Any, *, depth: int = 0, path: str = "",
             truncations: list[dict[str, object]] | None = None) -> Any:
    from domain_packs.finance_ashare.subagents.uzi_input_views import (
        compact_evidence_view,
    )

    return compact_evidence_view(value, max_sequence_items=20, max_text_chars=800,
                                 path=path, truncations=truncations)


def _group_citations_complete(group: QualitativeGroupResult) -> bool:
    return all(sum(e.url is not None for e in dim.evidence) >= 2 for dim in group.dimensions)


def validate_group(
    group: QualitativeGroupResult,
    expected_dimensions: tuple[str, str],
    evidence_bundle: Mapping[str, _DimensionContext],
) -> None:
    actual = [row.dimension_id for row in group.dimensions]
    if len(actual) != len(set(actual)) or set(actual) != set(expected_dimensions):
        raise UziQualitativeValidationError(
            field="dimensions", code="qualitative_dimension_membership_mismatch",
        )
    for dimension_index, dimension in enumerate(group.dimensions):
        allowed = set(evidence_bundle[dimension.dimension_id]["allowed_urls"])
        findings = [" ".join(evidence.finding.split()).casefold() for evidence in dimension.evidence]
        if len(findings) != len(set(findings)):
            raise UziQualitativeValidationError(
                field=f"dimensions.{dimension_index}.evidence", code="qualitative_repeated_finding",
            )
        cited = [evidence.url for evidence in dimension.evidence if evidence.url is not None]
        ungrounded = sorted(set(cited) - allowed)
        if ungrounded:
            bad_sample = [str(url)[:160] for url in ungrounded[:4]]
            ok_sample = [str(url)[:160] for url in sorted(allowed)[:6]]
            raise UziQualitativeValidationError(
                field=f"dimensions.{dimension_index}.evidence",
                code="qualitative_ungrounded_url",
                detail=(
                    f"dim={dimension.dimension_id}; "
                    f"invalid_urls={json.dumps(bad_sample, ensure_ascii=False)}; "
                    f"allowed_urls_sample={json.dumps(ok_sample, ensure_ascii=False)}"
                ),
            )


def _input_evidence_gaps(evidence_bundle: Mapping[str, _DimensionContext]) -> list[str]:
    return [f"{dimension}:frozen_citations_unavailable"
            for dimension, context in evidence_bundle.items() if not context["allowed_urls"]]


def _with_frozen_input_failures(
    failures: list[dict[str, object]], evidence_bundle: Mapping[str, _DimensionContext],
) -> list[dict[str, object]]:
    """Diagnose failed execution after the Agent call; never relax URL checks."""
    records = [dict(row) for row in failures]
    for label, dimensions in QUALITATIVE_GROUPS:
        stage = f"qualitative_{label}"
        if any(not evidence_bundle[dimension]["allowed_urls"] for dimension in dimensions) and not any(
            row.get("stage") == stage and row.get("kind") == "source_gap" for row in records
        ):
            records.append({"stage": stage, "kind": "source_gap", "error_type": "FrozenEvidenceUnavailable"})
    return records


__all__ = [
    "COMPANY_CONTEXT_TYPES",
    "DEFAULT_PROMPT_VIEW_MAX_CHARACTERS",
    "QUALITATIVE_GROUPS",
    "QUALITATIVE_SOURCE_ATTRIBUTION_RULES",
    "QualitativeAssociation",
    "QualitativeDimension",
    "QualitativeEvidence",
    "QualitativeGroupResult",
    "apply_qualitative_deep_dive",
    "build_dimension_context",
    "build_group_user_prompt",
    "check_qualitative_prompt_budget",
    "compact_frozen_reader_hints",
    "compact_qualitative_value",
    "fixed_report_inputs",
    "validate_group",
]
