from __future__ import annotations

from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass
from pathlib import Path
from typing import (
    NamedTuple,
    TypedDict,
    TypeVar,
    cast,
)

from pydantic import BaseModel

from domain_packs.finance_ashare import prompt_templates as prompts
from domain_packs.finance_ashare.subagents.runtime_inputs import (
    parse_section,
)
from domain_packs.finance_ashare.subagents.uzi_analysis_evidence import (
    evidence_path_retry_feedback,
    leaf_paths,
    normalize_evidence_paths,
)
from domain_packs.finance_ashare.subagents.uzi_analysis_payloads import (
    AgentDataGapAcknowledgement,
    AgentDimensionCommentary,
    AgentDimensionPayload,
)
from domain_packs.finance_ashare.subagents.uzi_analysis_stages import (
    agent_stage_cache_path,
    compact_json,
    load_agent_stage_cache,
    notify_progress,
    notify_stage_cache_hit,
    parse_agent_stage,
    raise_exhausted_stage,
    resolve_analysis_reasoning_effort,
    review_feedback_for_agent_stage,
    write_agent_stage_cache,
)
from domain_packs.finance_ashare.subagents.uzi_analysis_symbol import (
    qualitative_research_context,
)
from domain_packs.finance_ashare.subagents.uzi_llm_support import (
    UziStageFailures,
    model_failure_record,
    resolve_uzi_llm_worker_count,
    submit_uzi_stage,
)
from domain_packs.finance_ashare.subagents.uzi_native_agent_protocol import (
    native_agent_protocol,
)
from domain_packs.finance_ashare.subagents.uzi_stage_progress import (
    AnalysisStageProgress,
)
from research_system.runtime.event_store import record_runtime_failure


class FrozenAnalysis(TypedDict):
    raw: dict[str, object]
    dimension_scores: object
    panel: dict[str, object]
    recovery_tasks: object


@dataclass(frozen=True)
class NarrativeRequest:
    raw: dict[str, object]
    llm_provider: object
    profile: str
    school: str | None
    analysis_cycle: int
    full_agent_workflow: bool
    qualitative_research: dict[str, object] | None
    review_feedback: list[dict[str, object]]
    rule_panel: dict[str, object] | None
    executor: type[ThreadPoolExecutor]
    clock: Callable[[], float]
    missing_price: str
    expected_dimensions: tuple[str, ...]
    debate_required: bool


@dataclass(frozen=True)
class NarrativeSession:
    request: NarrativeRequest
    panel_methodology: list[dict[str, object]]
    frozen: FrozenAnalysis
    research_prompt: str
    allowed_paths: set[str]
    numeric_paths: set[str]
    base_system_prompt: str
    debate_instruction: str
    progress_callback: AnalysisStageProgress

    def stage(
        self,
        name: str,
        ordinal: int,
        system_prompt: str,
        user_prompt: str,
        feedback: list[dict[str, object]],
    ) -> StagePrompt:
        cache_path = (
            agent_stage_cache_path(
                self.request.llm_provider,
                profile=self.request.profile,
                stage=name,
                system_prompt=system_prompt,
            )
            if not feedback
            else None
        )
        return StagePrompt(self, name, ordinal, system_prompt, user_prompt, cache_path)


_Payload = TypeVar("_Payload", bound=BaseModel)


@dataclass(frozen=True)
class StagePrompt:
    session: NarrativeSession
    name: str
    ordinal: int
    system_prompt: str
    user_prompt: str
    cache_path: Path | None

    def read(
        self, schema: type[_Payload], retry_feedback: str
    ) -> tuple[_Payload, bool]:
        cached = (
            load_agent_stage_cache(self.cache_path, schema=schema)
            if not retry_feedback
            else None
        )
        if cached is not None:
            notify_stage_cache_hit(
                self.session.progress_callback,
                symbol=str(self.session.request.raw.get("ticker") or ""),
                profile=self.session.request.profile,
                stage=self.name,
                stage_index=self.ordinal,
                stage_total=self.session.progress_callback.total,
                analysis_cycle=self.session.request.analysis_cycle,
            )
            return cast(_Payload, cached), True
        result = parse_agent_stage(
            self.session.request.llm_provider,
            stage=self.name,
            symbol=str(self.session.request.raw.get("ticker") or ""),
            profile=self.session.request.profile,
            system_prompt=self.system_prompt,
            user_prompt=f"{retry_feedback}{self.user_prompt}",
            schema=schema,
            clock=self.session.request.clock,
            temperature=0.1,
            reasoning_effort=resolve_analysis_reasoning_effort(
                self.session.request.llm_provider, self.session.request.profile
            ),
            progress_callback=self.session.progress_callback,
            stage_index=self.ordinal,
            stage_total=self.session.progress_callback.total,
            analysis_cycle=self.session.request.analysis_cycle,
        )

        return (
            result if isinstance(result, schema) else schema.model_validate(result)
        ), False

    def complete(self, payload: BaseModel, cache_hit: bool) -> None:
        if not cache_hit:
            write_agent_stage_cache(self.cache_path, payload)
        self.session.progress_callback.complete(
            self.name, ordinal=self.ordinal, cache_hit=cache_hit
        )


def _project_dimensions(
    frozen: FrozenAnalysis, dimension_batch: tuple[str, ...]
) -> dict[str, object]:
    included_raw_dimensions = list(dimension_batch)
    if "0_basic" not in included_raw_dimensions:
        included_raw_dimensions.append("0_basic")
    if "10_valuation" in dimension_batch:
        included_raw_dimensions.append("20_valuation_models")
    raw_dimensions = dict(parse_section(frozen["raw"].get("dimensions")))
    raw: dict[str, object] = {
        key: frozen["raw"].get(key)
        for key in ("ticker", "market")
        if key in frozen["raw"]
    }
    dimension_evidence: dict[str, object] = {
        "raw": raw,
        # The score envelope is already small and its dimension rows live
        # below ``dimensions``. Preserve the native object shape and path
        # identities instead of inventing a batch-specific projection.
        "dimension_scores": frozen["dimension_scores"],
        # Keep the original list and indexes so recovery paths remain
        # identical to the full frozen ArtifactBoard object.
        "recovery_tasks": frozen["recovery_tasks"],
    }
    raw["dimensions"] = {
        key: raw_dimensions[key]
        for key in dict.fromkeys(included_raw_dimensions)
        if key in raw_dimensions
    }
    return dimension_evidence


def _dimension_prompt(
    session: NarrativeSession,
    dimension_batch: tuple[str, ...],
    stage_name: str,
    ordinal: int,
) -> tuple[StagePrompt, set[str]]:
    stage_feedback = review_feedback_for_agent_stage(
        session.request.review_feedback,
        stage="dimensions",
        dimension_keys=dimension_batch,
        stage_id=stage_name,
    )
    raise_exhausted_stage(stage_feedback, stage_name)
    stage_feedback_json = compact_json(stage_feedback)
    dimension_evidence = _project_dimensions(session.frozen, dimension_batch)
    dimension_allowed_paths = set(leaf_paths(dimension_evidence))
    if not dimension_allowed_paths.issubset(session.allowed_paths):
        raise ValueError("dimension evidence projection changed frozen path identities")
    dimension_system_prompt = prompts.TEMPLATES["dimensions_system"].format(
        base=session.base_system_prompt,
        protocol=native_agent_protocol("dimensions"),
        research=qualitative_research_prompt(
            qualitative_research_context(
                session.request.qualitative_research, dimension_keys=dimension_batch
            )
        ),
        evidence=compact_json(dimension_evidence),
        paths=compact_json(sorted(dimension_allowed_paths)),
    )
    dimension_prompt = prompts.TEMPLATES["dimensions_user"].format(
        dimensions=",".join(dimension_batch),
        feedback=stage_feedback_json,
    )
    return session.stage(
        stage_name, ordinal, dimension_system_prompt, dimension_prompt, stage_feedback
    ), dimension_allowed_paths


def _check_batch(
    dimensions_payload: AgentDimensionPayload,
    dimension_batch: tuple[str, ...],
    dimension_allowed_paths: set[str],
) -> dict[str, list[str]]:
    actual_batch = {row.dimension_id for row in dimensions_payload.dimensions}
    expected_batch = set(dimension_batch)
    if actual_batch != expected_batch:
        raise ValueError(
            "dimension transport batch does not match the selected UZI profile; "
            f"missing={sorted(expected_batch - actual_batch)}, "
            f"extra={sorted(actual_batch - expected_batch)}"
        )
    invalid_gap_ids = {
        row.dimension_id for row in dimensions_payload.data_gaps
    } - expected_batch
    if invalid_gap_ids:
        raise ValueError(
            "dimension transport batch contains data gaps for other dimensions: "
            f"{sorted(invalid_gap_ids)}"
        )
    unknown_rows: dict[str, list[str]] = {}
    for row in dimensions_payload.dimensions:
        row.commentary.evidence_paths = normalize_evidence_paths(
            row.commentary.evidence_paths,
            allowed_paths=dimension_allowed_paths,
            max_items=8,
        )
        unknown_paths = sorted(
            set(row.commentary.evidence_paths) - dimension_allowed_paths
        )
        if unknown_paths:
            unknown_rows[row.dimension_id] = unknown_paths
    return unknown_rows


_BATCH_SIZE = 5


def _generate_dimension_batch(
    session: NarrativeSession, offset: int, batch_stage_index: int
) -> AgentDimensionPayload:
    dimension_batch = session.request.expected_dimensions[offset : offset + _BATCH_SIZE]
    stage_name = f"dimensions_{offset + 1}_{offset + len(dimension_batch)}"
    prompt, dimension_allowed_paths = _dimension_prompt(
        session, dimension_batch, stage_name, batch_stage_index
    )
    stage_retry_feedback = ""
    seen_stage_failure_signatures: set[tuple[str, ...]] = set()
    while True:
        dimensions_payload, loaded_from_cache = prompt.read(
            AgentDimensionPayload, stage_retry_feedback
        )
        unknown_rows = _check_batch(
            dimensions_payload, dimension_batch, dimension_allowed_paths
        )
        if not unknown_rows:
            prompt.complete(dimensions_payload, loaded_from_cache)
            return dimensions_payload
        signature = tuple(
            f"{dimension_id}:{path}"
            for dimension_id, paths in sorted(unknown_rows.items())
            for path in paths
        )
        if signature in seen_stage_failure_signatures:
            raise ValueError(
                "dimension stage repeated unknown evidence paths after targeted repair: "
                f"{list(signature)[:20]}"
            )
        seen_stage_failure_signatures.add(signature)
        stage_retry_feedback = evidence_path_retry_feedback(
            unknown_rows,
            allowed_paths=dimension_allowed_paths,
        )
        notify_progress(
            session.progress_callback,
            current_action=(
                f"UZI 第 {session.request.analysis_cycle} 轮：证据路径校验未通过，"
                f"仅重试 {stage_name}"
            ),
            next_action="从冻结证据候选中逐字符复制合法叶子路径",
            progress_percent=min(78, 5 + batch_stage_index * 8),
            stage=f"{stage_name}_repair",
            cycle=session.request.analysis_cycle,
        )


class DimensionDraft(NamedTuple):
    dimension_rows: list[AgentDimensionCommentary]
    gap_rows: list[AgentDataGapAcknowledgement]
    stage_index: int


def generate_dimensions(session: NarrativeSession) -> DimensionDraft:
    dimension_rows: list[AgentDimensionCommentary] = []
    gap_rows: list[AgentDataGapAcknowledgement] = []
    stage_index = 0
    dimension_specs = [
        (offset, index)
        for index, offset in enumerate(
            range(0, len(session.request.expected_dimensions), _BATCH_SIZE),
            start=1,
        )
    ]
    dimension_results: dict[int, AgentDimensionPayload] = {}
    dimension_workers = resolve_uzi_llm_worker_count(
        session.request.llm_provider,
        len(dimension_specs),
        ceiling=4,
    )
    for wave_start in range(0, len(dimension_specs), dimension_workers):
        wave = dimension_specs[wave_start : wave_start + dimension_workers]
        wave_failures: list[dict[str, object]] = []
        with session.request.executor(
            max_workers=dimension_workers,
            thread_name_prefix="uzi-dimensions",
        ) as pool:
            futures = {
                submit_uzi_stage(
                    pool, _generate_dimension_batch, session, offset, index
                ): offset
                for offset, index in wave
            }
            for future in as_completed(futures):
                try:
                    dimension_results[futures[future]] = future.result()
                except Exception as exc:  # noqa: BLE001 - One failed dimension batch must retain the other wave outcomes.
                    record_runtime_failure("uzi.dimension_batch", exc)
                    offset = futures[future]
                    stage = f"dimensions_{offset + 1}_{min(offset + _BATCH_SIZE, len(session.request.expected_dimensions))}"
                    wave_failures.extend(
                        exc.failures
                        if isinstance(exc, UziStageFailures)
                        else [model_failure_record(exc, stage=stage)]
                    )
        if wave_failures:
            raise UziStageFailures(wave_failures)
    for offset, batch_stage_index in dimension_specs:
        dimensions_payload = dimension_results[offset]
        dimension_rows.extend(dimensions_payload.dimensions)
        gap_rows.extend(dimensions_payload.data_gaps)
        stage_index = max(stage_index, batch_stage_index)

    return DimensionDraft(dimension_rows, gap_rows, stage_index)


def qualitative_research_prompt(context: dict[str, object]) -> str:
    if not context:
        return ""
    return prompts.TEMPLATES["research_context"].format(context=compact_json(context))
