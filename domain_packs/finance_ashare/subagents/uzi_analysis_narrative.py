from __future__ import annotations

import math
from collections.abc import Iterable, Mapping
from concurrent.futures import as_completed
from copy import deepcopy
from typing import (
    Any,
    cast,
)

from domain_packs.finance_ashare import prompt_templates as prompts
from domain_packs.finance_ashare.subagents.uzi_analysis_dimensions import (
    DimensionDraft,
    FrozenAnalysis,
    NarrativeRequest,
    NarrativeSession,
    StagePrompt,
    generate_dimensions,
    qualitative_research_prompt,
)
from domain_packs.finance_ashare.subagents.uzi_analysis_evidence import (
    compact_analysis_value,
    compact_panel_for_agent,
    compact_raw_for_agent,
    evidence_path_retry_feedback,
    leaf_paths,
    narrative_core_evidence_paths,
    normalize_evidence_paths,
    normalize_narrative_core_paths,
    normalize_payload_paths,
    path_number,
    path_value,
)
from domain_packs.finance_ashare.subagents.uzi_analysis_payloads import (
    AgentAnalysisPayload,
    AgentBuyZone,
    AgentBuyZonePayload,
    AgentBuyZones,
    AgentDimensionCommentary,
    AgentNarrative,
    AgentNarrativeCorePayload,
    ProgressCallback,
    to_upstream_agent_analysis,
    validate_grounding,
    validate_profile_payload,
)
from domain_packs.finance_ashare.subagents.uzi_analysis_stages import (
    compact_json,
    notify_progress,
    raise_exhausted_stage,
    review_feedback_for_agent_stage,
)
from domain_packs.finance_ashare.subagents.uzi_analysis_symbol import (
    qualitative_research_context,
)
from domain_packs.finance_ashare.subagents.uzi_input_views import (
    without_native_demo_holdings,
)
from domain_packs.finance_ashare.subagents.uzi_llm_support import (
    UziStageFailures,
    check_uzi_request_control,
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
from domain_packs.finance_ashare.vendor.uzi_3_9_2.runtime import (
    UZI_SOURCE_COMMIT,
)
from research_system.runtime.event_store import record_runtime_failure
from research_system.runtime.providers.errors import LLMProviderError


def narrative_model_evidence(raw: Mapping[str, Any]) -> dict[str, object]:
    """Task4 inputs at original paths; omit unrelated products/chart series.

    The narrative reviews assumptions, valuation conflicts, catalysts and IC
    risks. Full chart projections remain in frozen raw/report artifacts and
    are not repeated together with thousands of path strings in this request.
    """
    selected = {}
    fields = {
        "20_valuation_models": ("dcf", "comps", "lbo"),
        "21_research_workflow": ("catalyst_calendar",),
        "22_deep_methods": ("ic_memo",),
    }
    for key, names in fields.items():
        if key not in raw.get("dimensions", {}):
            continue
        row = deepcopy(raw["dimensions"][key])
        if isinstance(row, dict) and isinstance(row.get("data"), dict):
            row["data"] = {
                name: row["data"][name] for name in names if name in row["data"]
            }
            dcf = row["data"].get("dcf")
            if key == "20_valuation_models" and isinstance(dcf, dict):
                row["data"]["dcf"] = {
                    name: value
                    for name, value in dcf.items()
                    if name
                    not in {
                        "projected_fcf_yi",
                        "pv_fcf_yi",
                        "year_labels",
                        "sensitivity_table",
                    }
                }
            memo = row["data"].get("ic_memo")
            if (
                key == "22_deep_methods"
                and isinstance(memo, dict)
                and isinstance(memo.get("sections"), dict)
            ):
                # Task4 asks for the IC risks, not a duplicate company/financial
                # snapshot, valuation table or hypothetical portfolio scenarios.
                memo["sections"] = {
                    name: value
                    for name, value in memo["sections"].items()
                    if name in {"I_exec_summary", "VI_risks_mitigants"}
                }
        selected[key] = row
    return {"dimensions": selected}


def _extract_methodology(panel_view: dict[str, object]) -> list[dict[str, object]]:
    panel_methodology = []
    member_key = "investors" if "investors" in panel_view else "votes"
    for row in cast(list[dict[str, object]], panel_view.get(member_key, [])):
        method = {"investor_id": row.get("investor_id")}
        for key in (
            "reasoning",
            "comment",
            "pass",
            "fail",
            "pass_rules",
            "fail_rules",
            "what_would_change_my_mind",
        ):
            if key in row:
                method[key] = row.pop(key)
        # These IDs are a host-derived duplicate of the full native rules,
        # not additional source evidence. Avoid repeating each ID and path.
        row.pop("pass_rule_ids", None)
        row.pop("fail_rule_ids", None)
        panel_methodology.append(method)
    return panel_methodology


def _base_prompt(
    profile: str,
    school: str | None,
    full_agent_workflow: bool,
    view_truncations: list[dict[str, object]],
) -> str:
    from domain_packs.finance_ashare.subagents.uzi_input_views import (
        PROMPT_EVIDENCE_VIEW_VERSION,
    )

    base_system_prompt = prompts.TEMPLATES["analysis"].format(
        profile=profile,
        workflow="full" if full_agent_workflow else "profile",
        commit=UZI_SOURCE_COMMIT,
        view=compact_json(
            {"version": PROMPT_EVIDENCE_VIEW_VERSION, "truncations": view_truncations}
        ),
    )
    if school:
        base_system_prompt += prompts.TEMPLATES["locked_school"].format(school=school)
    return base_system_prompt


def prepare_narrative(
    request: NarrativeRequest,
    dimensions: dict[str, object],
    panel: dict[str, object],
    recovery_tasks: list[dict[str, object]],
    progress_callback: ProgressCallback | None,
) -> NarrativeSession:
    view_truncations: list[dict[str, object]] = []
    panel_view = compact_panel_for_agent(
        panel, school=request.school, truncations=view_truncations
    )
    panel_methodology = _extract_methodology(panel_view)
    frozen: FrozenAnalysis = {
        "raw": compact_raw_for_agent(
            without_native_demo_holdings(request.raw), truncations=view_truncations
        ),
        "dimension_scores": compact_analysis_value(
            dimensions, path="dimension_scores", truncations=view_truncations
        ),
        "panel": panel_view,
        "recovery_tasks": compact_analysis_value(
            recovery_tasks, path="recovery_tasks", truncations=view_truncations
        ),
    }
    research_prompt = qualitative_research_prompt(
        qualitative_research_context(request.qualitative_research)
    )
    allowed_paths = set(leaf_paths(frozen))
    numeric_paths = {
        path for path in allowed_paths if path_number(frozen, path) is not None
    }
    base_system_prompt = _base_prompt(
        request.profile, request.school, request.full_agent_workflow, view_truncations
    )
    debate_instruction = (
        prompts.TEMPLATES["debate"]
        if request.debate_required
        else prompts.TEMPLATES["no_debate"]
    )
    stages = AnalysisStageProgress(
        progress_callback,
        total=math.ceil(len(request.expected_dimensions) / 5) + 5,
        cycle=request.analysis_cycle,
    )
    return NarrativeSession(
        request,
        panel_methodology,
        frozen,
        research_prompt,
        allowed_paths,
        numeric_paths,
        base_system_prompt,
        debate_instruction,
        stages,
    )


def _narrative_evidence(
    session: NarrativeSession, dimension_rows: list[AgentDimensionCommentary]
) -> tuple[dict[str, object], set[str]]:
    dimension_commentary_drafts = {
        row.dimension_id: row.commentary.model_dump(mode="json")
        for row in dimension_rows
    }
    cited_dimension_paths = sorted(
        {path for row in dimension_rows for path in row.commentary.evidence_paths}
    )
    cited_real_values = {
        path: path_value(session.frozen, path) for path in cited_dimension_paths
    }
    narrative_evidence = {
        "dimension_commentary_drafts": dimension_commentary_drafts,
        "cited_real_evidence_values_by_original_path": cited_real_values,
        "dimension_scores": session.frozen["dimension_scores"],
        "panel": session.frozen["panel"],
        "recovery_tasks": session.frozen["recovery_tasks"],
        # Native Task1.5/4 reviews models, catalyst calendar and IC risks.
        # Do not let an earlier commentary's citation choices hide this input.
        "raw": narrative_model_evidence(session.frozen["raw"]),
    }
    narrative_allowed_paths = set(cited_dimension_paths)
    narrative_allowed_paths.update(
        leaf_paths({"dimension_scores": session.frozen["dimension_scores"]})
    )
    narrative_allowed_paths.update(leaf_paths({"panel": session.frozen["panel"]}))
    narrative_allowed_paths.update(
        leaf_paths({"recovery_tasks": session.frozen["recovery_tasks"]})
    )
    narrative_allowed_paths.update(leaf_paths({"raw": narrative_evidence["raw"]}))
    if not narrative_allowed_paths.issubset(session.allowed_paths):
        raise ValueError("narrative evidence projection changed frozen path identities")
    return narrative_evidence, narrative_allowed_paths


def _narrative_prompt(
    session: NarrativeSession, draft: DimensionDraft
) -> tuple[StagePrompt, set[str]]:
    narrative_evidence, narrative_allowed_paths = _narrative_evidence(
        session, draft.dimension_rows
    )
    full_debate_contract = (
        f"{session.debate_instruction}\n" if session.request.full_agent_workflow else ""
    )
    rule_comparison_prompt = ""
    if session.request.rule_panel is not None:
        # Task3.3 compares Agent scores with the untouched rule skeleton.
        # Keep this diagnostic input outside market facts / price bases.
        rule_scores = {
            str(row["investor_id"]): row.get("score")
            for row in cast(
                Iterable[object],
                session.request.rule_panel.get(
                    "investors", session.request.rule_panel.get("votes", [])
                ),
            )
            if isinstance(row, dict)
            and row.get("investor_id")
            and (
                not session.request.school
                or str(row.get("school") or row.get("group") or "")
                == session.request.school
            )
        }
        rule_comparison_prompt = prompts.TEMPLATES["rule_comparison"].format(
            scores=compact_json({"rule_scores_by_investor_id": rule_scores}),
        )
    narrative_system_prompt = prompts.TEMPLATES["narrative_system"].format(
        base=session.base_system_prompt,
        protocol=native_agent_protocol("narrative"),
        research=session.research_prompt,
        debate=full_debate_contract,
        comparison=rule_comparison_prompt,
        panel=compact_json(session.panel_methodology),
        evidence=compact_json(narrative_evidence),
        paths=compact_json(sorted(narrative_allowed_paths)),
    )
    feedback = review_feedback_for_agent_stage(
        session.request.review_feedback, stage="narrative"
    )
    narrative_core_prompt = prompts.TEMPLATES["narrative_user"].format(
        debate=session.debate_instruction, feedback=compact_json(feedback)
    )
    raise_exhausted_stage(session.request.review_feedback, "narrative_core")
    return session.stage(
        "narrative_core",
        draft.stage_index + 1,
        narrative_system_prompt,
        narrative_core_prompt,
        feedback,
    ), narrative_allowed_paths


def _generate_core(
    session: NarrativeSession, draft: DimensionDraft
) -> AgentNarrativeCorePayload:
    prompt, narrative_allowed_paths = _narrative_prompt(session, draft)
    stage_index = prompt.ordinal
    narrative_retry_feedback = ""
    seen_narrative_failure_signatures: set[tuple[str, ...]] = set()
    while True:
        narrative_core_payload, narrative_loaded_from_cache = prompt.read(
            AgentNarrativeCorePayload, narrative_retry_feedback
        )
        if (
            session.request.debate_required
            and narrative_core_payload.great_divide_override is None
        ):
            # Reject before caching or requesting price stages; route recovery
            # to this stage alone, not all successful dimension requests.
            raise UziStageFailures(
                [
                    model_failure_record(
                        ValueError(
                            "full SKILL requires great_divide_override with three rounds per side"
                        ),
                        stage="narrative_core",
                    )
                ]
            )
        try:
            normalize_narrative_core_paths(
                narrative_core_payload,
                allowed_paths=narrative_allowed_paths,
            )
        except ValueError:
            unknown_narrative_paths = sorted(
                narrative_core_evidence_paths(narrative_core_payload)
                - narrative_allowed_paths
            )
            if not unknown_narrative_paths:
                raise
            signature = tuple(unknown_narrative_paths)
            if signature in seen_narrative_failure_signatures:
                raise ValueError(
                    "narrative stage repeated unknown evidence paths after targeted repair: "
                    f"{unknown_narrative_paths[:20]}"
                )
            seen_narrative_failure_signatures.add(signature)
            narrative_retry_feedback = evidence_path_retry_feedback(
                {"narrative_core": unknown_narrative_paths},
                allowed_paths=narrative_allowed_paths,
            )
            notify_progress(
                session.progress_callback,
                current_action=(
                    f"UZI 第 {session.request.analysis_cycle} 轮：证据路径校验未通过，"
                    "仅重试 narrative_core"
                ),
                next_action="从冻结证据候选中逐字符复制合法叶子路径",
                progress_percent=min(78, 5 + stage_index * 8),
                stage="narrative_core_repair",
                cycle=session.request.analysis_cycle,
            )
            continue
        prompt.complete(narrative_core_payload, narrative_loaded_from_cache)
        return narrative_core_payload


def _zone_paths(numeric_paths: set[str], dimension_keys: tuple[str, ...]) -> set[str]:
    raw_prefixes = tuple(
        f"raw.dimensions.{dimension_key}." for dimension_key in dimension_keys
    )
    score_prefixes = tuple(
        f"dimension_scores.dimensions.{dimension_key}."
        for dimension_key in dimension_keys
    )
    zone_numeric_paths = {
        path
        for path in numeric_paths
        if path.startswith(raw_prefixes)
        or path == "dimension_scores.fundamental_score"
        or path.startswith(score_prefixes)
        or (path.startswith("panel.") and not path.startswith("panel.investors["))
    }
    return zone_numeric_paths


def _zone_prompt(
    session: NarrativeSession,
    zone_name: str,
    dimension_keys: tuple[str, ...],
    zone_stage_index: int,
) -> tuple[StagePrompt, set[str]]:
    stage_feedback = review_feedback_for_agent_stage(
        session.request.review_feedback,
        stage="buy_zone",
        zone_name=zone_name,
    )
    zone_numeric_paths = _zone_paths(session.numeric_paths, dimension_keys)
    numeric_values_by_path = {
        path: path_number(session.frozen, path) for path in sorted(zone_numeric_paths)
    }
    numeric_system_prompt = prompts.TEMPLATES["buy_zone_system"].format(
        base=session.base_system_prompt,
        protocol=native_agent_protocol("buy_zone"),
        research=session.research_prompt,
        zone=zone_name,
        missing_price=session.request.missing_price,
        values=compact_json(numeric_values_by_path),
    )
    buy_zone_prompt = prompts.TEMPLATES["buy_zone_user"].format(
        zone=zone_name,
        missing_price=session.request.missing_price,
        feedback=compact_json(stage_feedback),
    )
    zone_stage = f"buy_zone_{zone_name}"
    raise_exhausted_stage(session.request.review_feedback, zone_stage)
    return session.stage(
        zone_stage,
        zone_stage_index,
        numeric_system_prompt,
        buy_zone_prompt,
        stage_feedback,
    ), zone_numeric_paths


def _generate_buy_zone(
    session: NarrativeSession,
    zone_name: str,
    dimension_keys: tuple[str, ...],
    zone_stage_index: int,
) -> AgentBuyZone:
    prompt, zone_numeric_paths = _zone_prompt(
        session, zone_name, dimension_keys, zone_stage_index
    )
    zone_stage = prompt.name
    stage_retry_feedback = ""
    seen_zone_failure_signatures: set[tuple[str, ...]] = set()
    while True:
        buy_zone_payload, zone_loaded_from_cache = prompt.read(
            AgentBuyZonePayload, stage_retry_feedback
        )
        buy_zone_payload.zone.basis_fields = normalize_evidence_paths(
            buy_zone_payload.zone.basis_fields,
            allowed_paths=zone_numeric_paths,
            max_items=6,
        )
        unknown_zone_paths = sorted(
            set(buy_zone_payload.zone.basis_fields) - zone_numeric_paths
        )
        if not unknown_zone_paths:
            prompt.complete(buy_zone_payload, zone_loaded_from_cache)
            return buy_zone_payload.zone
        signature = tuple(unknown_zone_paths)
        if signature in seen_zone_failure_signatures:
            raise ValueError(
                f"buy_zone_{zone_name} repeated numeric evidence outside its "
                f"frozen projection after targeted repair: {unknown_zone_paths[:20]}"
            )
        seen_zone_failure_signatures.add(signature)
        stage_retry_feedback = evidence_path_retry_feedback(
            {zone_stage: unknown_zone_paths},
            allowed_paths=zone_numeric_paths,
        )
        notify_progress(
            session.progress_callback,
            current_action=(
                f"UZI 第 {session.request.analysis_cycle} 轮：数值证据路径校验未通过，"
                f"仅重试 {zone_stage}"
            ),
            next_action="从当前买入区间的真实数值白名单中复制合法路径",
            progress_percent=min(78, 5 + zone_stage_index * 8),
            stage=f"{zone_stage}_repair",
            cycle=session.request.analysis_cycle,
        )


_ZONE_DIMENSIONS = {
    "value": (
        "0_basic",
        "1_financials",
        "4_peers",
        "10_valuation",
        "20_valuation_models",
    ),
    "growth": (
        "0_basic",
        "1_financials",
        "5_chain",
        "6_research",
        "14_moat",
        "20_valuation_models",
    ),
    "technical": (
        "0_basic",
        "2_kline",
        "12_capital_flow",
        "16_lhb",
        "17_sentiment",
    ),
    "youzi": (
        "0_basic",
        "2_kline",
        "12_capital_flow",
        "15_events",
        "16_lhb",
        "17_sentiment",
        "18_trap",
        "19_contests",
    ),
}


def _generate_zones(
    session: NarrativeSession, stage_index: int
) -> dict[str, AgentBuyZone]:
    zone_payloads: dict[str, AgentBuyZone] = {}

    zone_specs = [
        (zone_name, dimension_keys, stage_index + index)
        for index, (zone_name, dimension_keys) in enumerate(
            _ZONE_DIMENSIONS.items(),
            start=1,
        )
    ]
    zone_workers = resolve_uzi_llm_worker_count(
        session.request.llm_provider,
        len(zone_specs),
        ceiling=4,
    )
    for wave_start in range(0, len(zone_specs), zone_workers):
        wave = zone_specs[wave_start : wave_start + zone_workers]
        wave_failures: list[dict[str, object]] = []
        with session.request.executor(
            max_workers=zone_workers,
            thread_name_prefix="uzi-buy-zones",
        ) as pool:
            futures = {
                submit_uzi_stage(
                    pool, _generate_buy_zone, session, zone_name, dimension_keys, index
                ): zone_name
                for zone_name, dimension_keys, index in wave
            }
            for future in as_completed(futures):
                if future.cancelled():
                    continue  # Never invent a failure for work that did not run.
                try:
                    zone_payloads[futures[future]] = future.result()
                except (
                    LLMProviderError,
                    OSError,
                    RuntimeError,
                    ValueError,
                    TypeError,
                    LookupError,
                ) as exc:  # Model errors and invalid zone outputs belong to their own wave.
                    record_runtime_failure("uzi.buy_zone", exc)
                    for pending in futures:
                        pending.cancel()
                    # A caller cancellation/deadline still aborts immediately;
                    # a local stage deadline must not hide a sibling's result.
                    # Cancellation and deadline can be bound at dispatch by an external provider.
                    check_uzi_request_control(
                        getattr(
                            session.request.llm_provider, "_uzi_cancellation", None
                        ),
                        getattr(session.request.llm_provider, "_uzi_deadline_at", None),
                    )
                    failures = (
                        exc.failures
                        if isinstance(exc, UziStageFailures)
                        else [
                            model_failure_record(
                                exc, stage=f"buy_zone_{futures[future]}"
                            )
                        ]
                    )
                    if any(row.get("kind") == "llm_cancelled" for row in failures):
                        raise UziStageFailures(failures) from exc
                    wave_failures.extend(failures)
        if wave_failures:
            raise UziStageFailures(wave_failures)
    return zone_payloads


def generate_narrative(session: NarrativeSession) -> dict[str, object]:
    draft = generate_dimensions(session)
    narrative_core_payload = _generate_core(session, draft)
    zone_payloads = _generate_zones(session, draft.stage_index + 1)
    payload = AgentAnalysisPayload(
        agent_reviewed=True,
        dim_commentary={
            row.dimension_id: row.commentary for row in draft.dimension_rows
        },
        panel_insights=narrative_core_payload.panel_insights,
        panel_evidence_paths=narrative_core_payload.panel_evidence_paths,
        great_divide_override=narrative_core_payload.great_divide_override,
        narrative_override=AgentNarrative(
            core_conclusion=narrative_core_payload.core_conclusion,
            conclusion_evidence_paths=(
                narrative_core_payload.conclusion_evidence_paths
            ),
            risks=narrative_core_payload.risks,
            buy_zones=AgentBuyZones(**zone_payloads),
        ),
        data_gap_acknowledged={row.dimension_id: row.reason for row in draft.gap_rows},
    )
    validate_profile_payload(
        payload,
        expected_dimensions=session.request.expected_dimensions,
        debate_required=bool(session.request.debate_required),
    )
    normalize_payload_paths(payload, allowed_paths=session.allowed_paths)
    validate_grounding(
        payload,
        allowed_paths=session.allowed_paths,
        numeric_paths=session.numeric_paths,
    )
    return to_upstream_agent_analysis(payload)
