"""Complete in-memory UZI 3.9.4 analysis on ArtifactBoard evidence.

The module executes the pinned upstream scoring, panel, synthesis, institutional
methods and mechanical self-review functions.  It does not read or write an
UZI cache and it never invokes an external UZI installation.  Agent OS supplies
the only model provider; every generated statement is grounded against the
frozen snapshot payload before it is admitted to ``agent_analysis``.
"""

from __future__ import annotations

import importlib
from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy
from threading import Event
from time import monotonic
from typing import (
    Any,
)

from domain_packs.finance_ashare import prompt_templates as prompts
from domain_packs.finance_ashare.subagents import uzi_analysis_payloads as payloads
from domain_packs.finance_ashare.subagents import uzi_llm_support, uzi_skill_completion
from domain_packs.finance_ashare.subagents.runtime_inputs import (
    parse_records,
    parse_section,
)
from domain_packs.finance_ashare.subagents.uzi_392_native_methods import build_uzi_raw
from domain_packs.finance_ashare.subagents.uzi_agent_roleplay import (
    build_native_panel_overrides,
)
from domain_packs.finance_ashare.subagents.uzi_analysis_dimensions import (
    NarrativeRequest,
)
from domain_packs.finance_ashare.subagents.uzi_analysis_evidence import (
    canonical_evidence_path,
    compact_analysis_value,
    compact_panel_for_agent,
    compact_raw_for_agent,
    leaf_paths,
    normalize_evidence_paths,
    normalize_payload_paths,
    path_number,
    path_value,
)
from domain_packs.finance_ashare.subagents.uzi_analysis_narrative import (
    generate_narrative,
    narrative_model_evidence,
    prepare_narrative,
)
from domain_packs.finance_ashare.subagents.uzi_analysis_panel import (
    align_feature_identity,
    apply_scoring_exclusions,
    deep_methods_compatible_raw,
    initialize_native_imports,
    native_panel_with_overrides,
    prepare_native_computation,
    profile_dimension_keys,
    score_native_panel,
    synthesize_native,
    uzi_native_environment,
    workflow_dimension_keys,
)
from domain_packs.finance_ashare.subagents.uzi_analysis_payloads import (
    QUALITATIVE_KEYS,
    UZI_SCHOOLS,
    AgentAnalysisPayload,
    ProgressCallback,
)
from domain_packs.finance_ashare.subagents.uzi_analysis_results import (
    SymbolRequest,
    failed_symbol_analysis,
)
from domain_packs.finance_ashare.subagents.uzi_analysis_review import (
    DeliveryReview,
    historical_pit_snapshot_rows,
    profile_empty_dimension_issues,
    run_native_python_review,
    self_review_compatible_raw,
)
from domain_packs.finance_ashare.subagents.uzi_analysis_stages import (
    acknowledge_native_warnings,
    agent_failure_kind,
    agent_repairable,
    provider_available,
    raise_exhausted_stage,
    review_feedback_for_agent_stage,
    safe_error_detail,
)
from domain_packs.finance_ashare.subagents.uzi_analysis_symbol import (
    AnalysisSteps,
    analyze_symbol,
    qualitative_research_context,
)
from domain_packs.finance_ashare.subagents.uzi_analysis_workflow import (
    PortfolioAnalysis,
    snapshot_rows_for_symbol,
)
from domain_packs.finance_ashare.subagents.uzi_llm_support import (
    with_uzi_request_control,
)
from domain_packs.finance_ashare.subagents.uzi_panel_registry import panel_for_profile
from domain_packs.finance_ashare.subagents.uzi_qualitative_deep_dive import (
    apply_qualitative_deep_dive,
)
from domain_packs.finance_ashare.vendor.uzi_3_9_2 import runtime as native_runtime

_BUY_ZONE_MISSING_PRICE_INSTRUCTION = prompts.TEMPLATES["missing_price"]


def profile_native_panel(
    panel: dict[str, object],
    profile: str,
    *,
    grounded_override_ids: set[str] | None = None,
) -> dict[str, object]:
    """Validate the complete panel emitted by fixed UZI 3.9.4.

    ``generate_panel`` iterates all 66 registered investors for every profile;
    the counts in ``analysis_profile.py`` are not consumed by that executable
    path.  Keep the full panel and only validate that no seat disappeared.
    """

    allowed_ids = {
        str(row.get("id") or "")
        for row in panel_for_profile(profile)
        if str(row.get("id") or "")
    }
    investors = [
        dict(row)
        for row in parse_records(panel.get("investors"))
        if str(row.get("investor_id") or "") in allowed_ids
    ]
    if len(investors) != len(allowed_ids):
        present = {str(row.get("investor_id") or "") for row in investors}
        raise ValueError(
            f"native panel is missing profile seats: {sorted(allowed_ids - present)}"
        )
    return score_native_panel(panel, investors, grounded_override_ids)


def panel_with_roleplay_overrides(
    panel: dict[str, object],
    overrides: dict[str, object],
    *,
    profile: str,
) -> dict[str, object]:
    """Build the post-roleplay panel used by downstream Agent synthesis.

    Upstream v3.9.4 applies overrides inside ``generate_synthesis``.  The full
    Agent workflow also needs panel-level narrative to see those decisions, so
    apply the same fields to an isolated copy first and recompute every panel
    aggregate.  The canonical panel is still updated by upstream synthesis.
    """

    result = deepcopy(panel)
    by_id = {
        str(row.get("investor_id") or ""): row
        for row in parse_records(result.get("investors"))
    }
    applied_ids: set[str] = set()
    for investor_id, override in dict(parse_section(overrides)).items():
        row = by_id.get(str(investor_id))
        if row is None or not isinstance(override, dict):
            continue
        for field in ("signal", "score", "headline", "reasoning", "comment", "verdict"):
            if field in override and override[field] is not None:
                row[field] = override[field]
        if not row.get("comment") and row.get("headline"):
            row["comment"] = row["headline"]
        applied_ids.add(str(investor_id))
    return profile_native_panel(
        result,
        profile,
        grounded_override_ids=applied_ids,
    )


def replay_native_alignment(
    raw: dict[str, object],
    *,
    profile: str,
    school: str | None = None,
    agent_analysis: dict[str, object] | None = None,
    panel: dict[str, object] | None = None,
) -> dict[str, object]:
    """Replay recorded Agent output through the actual production pure entries.

    An optional panel is the explicit Stage 2 input, possibly manually edited
    by the native Agent. Neither caller inputs nor frozen artifacts are changed.
    Model/workflow/PIT completion is not asserted by this deterministic replay.
    """
    prepared = prepare_native_computation(raw, profile=profile, school=school)
    initial_panel = deepcopy(panel if panel is not None else prepared["panel"])
    final_panel, synthesis = synthesize_native(
        prepared["raw_after_derivation"],
        prepared["dimensions"],
        initial_panel,
        agent_analysis=agent_analysis,
        profile=profile,
        school=school,
    )
    native_review = run_native_python_review(
        symbol=str(raw.get("full") or raw.get("ticker") or ""),
        profile=profile,
        school=school,
        raw=prepared["raw_after_derivation"],
        panel=final_panel,
        synthesis=synthesis,
        agent_analysis=agent_analysis,
    )
    return {
        **prepared,
        "panel_before_overrides": initial_panel,
        "panel": final_panel,
        "synthesis": synthesis,
        "native_python_review": native_review,
    }


def execute_native_analysis(
    snapshot_rows: list[dict[str, object]],
    symbols: list[str],
    *,
    profile: str,
    school: str | None = None,
    llm_provider: Any | None,
    cancellation: Event | None = None,
    deadline_at: float | None = None,
    recovery_history: list[dict[str, object]] | None = None,
    progress_callback: ProgressCallback | None = None,
    full_agent_workflow: bool = False,
    auxiliary_inputs: dict[str, dict[str, object]] | None = None,
) -> dict[str, object]:
    """Run the complete pinned pipeline for each requested symbol."""

    selected_profile = str(profile or "").strip().lower()
    if selected_profile not in {"lite", "medium", "deep"}:
        raise ValueError("research_profile is required; choose lite, medium or deep")
    selected_school = str(school or "").strip().upper() or None
    if selected_school is not None and selected_school not in UZI_SCHOOLS:
        raise ValueError("school must be one of A, B, C, D, E, F, G, H or I")
    initialize_native_imports()
    llm_provider = with_uzi_request_control(
        llm_provider,
        cancellation=cancellation,
        deadline_at=deadline_at,
        progress_callback=progress_callback,
    )

    return PortfolioAnalysis(
        snapshot_rows,
        selected_profile,
        selected_school,
        llm_provider,
        cancellation,
        deadline_at,
        full_agent_workflow,
        auxiliary_inputs,
        _execute_symbol,
        ThreadPoolExecutor,
    ).run(symbols, recovery_history, progress_callback)


def _execute_symbol(
    snapshot_rows: list[dict[str, object]],
    symbol: str,
    *,
    profile: str,
    school: str | None,
    llm_provider: Any | None,
    cancellation: Event | None,
    deadline_at: float | None = None,
    recovery_history: list[dict[str, object]],
    progress_callback: ProgressCallback | None = None,
    full_agent_workflow: bool = False,
    auxiliary_input: dict[str, object] | None = None,
) -> dict[str, object]:
    request = SymbolRequest(
        symbol,
        profile,
        school,
        llm_provider,
        cancellation,
        deadline_at,
        recovery_history,
        progress_callback,
        full_agent_workflow,
        auxiliary_input,
    )
    stages = AnalysisSteps(
        prepare_native_computation,
        apply_qualitative_deep_dive,
        build_native_panel_overrides,
        _generate_agent_analysis,
        _validate_agent_analysis,
        run_native_self_review,
        _acknowledge_native_warnings,
    )
    return analyze_symbol(snapshot_rows, request, stages)


def _generate_agent_analysis(
    raw: dict[str, object],
    dimensions: dict[str, object],
    panel: dict[str, object],
    *,
    profile: str,
    school: str | None,
    llm_provider: Any | None,
    recovery_tasks: list[dict[str, object]],
    review_feedback: list[dict[str, object]],
    progress_callback: ProgressCallback | None = None,
    analysis_cycle: int = 1,
    full_agent_workflow: bool = False,
    qualitative_research: dict[str, object] | None = None,
    rule_panel: dict[str, object] | None = None,
) -> dict[str, object] | None:
    if not provider_available(llm_provider):
        return None
    expected_dimensions = workflow_dimension_keys(
        profile,
        full_agent_workflow=full_agent_workflow,
    )
    native_profile = importlib.import_module("lib.analysis_profile").get_profile(
        profile
    )
    # Full SKILL Task4 requires Agent-authored debate even at medium/lite.
    # The legacy profile switch must not disable an explicitly full workflow.
    debate_required = full_agent_workflow or native_profile.enable_bull_bear_debate
    request = NarrativeRequest(
        raw=raw,
        llm_provider=llm_provider,
        profile=profile,
        school=school,
        analysis_cycle=analysis_cycle,
        full_agent_workflow=full_agent_workflow,
        qualitative_research=qualitative_research,
        review_feedback=review_feedback,
        rule_panel=rule_panel,
        executor=ThreadPoolExecutor,
        clock=monotonic,
        missing_price=_BUY_ZONE_MISSING_PRICE_INSTRUCTION,
        expected_dimensions=expected_dimensions,
        debate_required=debate_required,
    )
    session = prepare_narrative(
        request, dimensions, panel, recovery_tasks, progress_callback
    )
    return generate_narrative(session)


def _acknowledge_native_warnings(
    agent_analysis: dict[str, object],
    native_review: dict[str, object],
    *,
    llm_provider: Any,
    symbol: str,
    profile: str,
    input_hash: str,
    progress_callback: ProgressCallback | None = None,
    analysis_cycle: int = 1,
) -> dict[str, object]:
    return acknowledge_native_warnings(
        agent_analysis,
        native_review,
        clock=monotonic,
        llm_provider=llm_provider,
        symbol=symbol,
        profile=profile,
        input_hash=input_hash,
        progress_callback=progress_callback,
        analysis_cycle=analysis_cycle,
    )


def _validate_agent_analysis(
    agent_analysis: dict[str, object],
) -> list[dict[str, object]]:
    issues = importlib.import_module("lib.agent_analysis_validator").validate(
        agent_analysis
    )
    return [
        {
            "severity": str(issue.severity),
            "field": str(issue.field),
            "message": str(issue.message),
            "suggestion": str(issue.suggestion),
        }
        for issue in issues
    ]


def run_native_self_review(
    *,
    symbol: str,
    profile: str,
    school: str | None,
    raw: dict[str, object],
    dimensions: dict[str, object],
    panel: dict[str, object],
    synthesis: dict[str, object],
    agent_analysis: dict[str, object] | None,
    agent_validation_issues: list[dict[str, object]],
    roleplay: dict[str, object],
    qualitative_execution: dict[str, object],
    computation_error: str | None,
    full_agent_workflow: bool = False,
    historical_pit: bool = False,
) -> dict[str, object]:
    """Keep native checks intact; enforce full-Agent deliverables separately."""

    enabled_dimension_keys = set(profile_dimension_keys(profile))
    native_review = run_native_python_review(
        symbol=symbol,
        profile=profile,
        school=school,
        raw=raw,
        panel=panel,
        synthesis=synthesis,
        agent_analysis=agent_analysis,
    )
    # Host workflow findings remain a separate owner. The aggregate below is
    # only the backwards-compatible delivery gate, never the native result.
    review = DeliveryReview(
        symbol=symbol,
        profile=profile,
        school=school,
        raw=raw,
        agent_analysis=agent_analysis,
        roleplay=roleplay,
        qualitative_execution=qualitative_execution,
        computation_error=computation_error,
        full_agent_workflow=full_agent_workflow,
        historical_pit=historical_pit,
    )
    return review.combine(
        native_review, agent_validation_issues, enabled_dimension_keys
    )


# Direct users of the pinned pipeline also construct schema objects through this module.
GroundedText = payloads.GroundedText
GroundedRound = payloads.GroundedRound
AgentGreatDivide = payloads.AgentGreatDivide
GroundedRisk = payloads.GroundedRisk
AgentBuyZone = payloads.AgentBuyZone
AgentBuyZones = payloads.AgentBuyZones
AgentNarrative = payloads.AgentNarrative
AgentDimensionCommentary = payloads.AgentDimensionCommentary
AgentDataGapAcknowledgement = payloads.AgentDataGapAcknowledgement
AgentDimensionPayload = payloads.AgentDimensionPayload
AgentNarrativeCorePayload = payloads.AgentNarrativeCorePayload
AgentBuyZonePayload = payloads.AgentBuyZonePayload

NativeWarningAcknowledgements = uzi_skill_completion.NativeWarningAcknowledgements
full_skill_debate_complete = uzi_skill_completion.full_skill_debate_complete
UZI_ENVIRONMENT_LOCK = native_runtime.UZI_ENVIRONMENT_LOCK
UZI_SOURCE_COMMIT = native_runtime.UZI_SOURCE_COMMIT
UziStageFailures = uzi_llm_support.UziStageFailures
_QUALITATIVE_KEYS = QUALITATIVE_KEYS
_compact_panel_for_agent = compact_panel_for_agent
_narrative_model_evidence = narrative_model_evidence
_native_panel_with_overrides = native_panel_with_overrides
_qualitative_research_context = qualitative_research_context
_synthesize_native = synthesize_native

__all__ = [
    "AgentAnalysisPayload",
    "agent_failure_kind",
    "agent_repairable",
    "align_feature_identity",
    "apply_scoring_exclusions",
    "build_uzi_raw",
    "canonical_evidence_path",
    "compact_analysis_value",
    "compact_raw_for_agent",
    "deep_methods_compatible_raw",
    "execute_native_analysis",
    "failed_symbol_analysis",
    "historical_pit_snapshot_rows",
    "initialize_native_imports",
    "leaf_paths",
    "normalize_evidence_paths",
    "normalize_payload_paths",
    "panel_with_roleplay_overrides",
    "path_number",
    "path_value",
    "prepare_native_computation",
    "profile_empty_dimension_issues",
    "profile_native_panel",
    "raise_exhausted_stage",
    "review_feedback_for_agent_stage",
    "run_native_self_review",
    "safe_error_detail",
    "self_review_compatible_raw",
    "snapshot_rows_for_symbol",
    "uzi_native_environment",
    "workflow_dimension_keys",
]
