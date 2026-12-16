from __future__ import annotations

import importlib
import math
from collections.abc import Callable
from copy import deepcopy
from dataclasses import dataclass, field
from typing import (
    cast,
)

from domain_packs.finance_ashare.subagents.runtime_inputs import (
    parse_records,
    parse_section,
    parse_values,
)
from domain_packs.finance_ashare.subagents.uzi_392_native_methods import build_uzi_raw
from domain_packs.finance_ashare.subagents.uzi_agent_roleplay import (
    native_roleplay_group_count,
)
from domain_packs.finance_ashare.subagents.uzi_analysis_panel import (
    NativeComputation,
    initialize_native_imports,
    native_panel_with_overrides,
    synthesize_native,
    validate_native_panel_overrides,
    workflow_dimension_keys,
)
from domain_packs.finance_ashare.subagents.uzi_analysis_payloads import (
    QUALITATIVE_KEYS,
    ProgressCallback,
)
from domain_packs.finance_ashare.subagents.uzi_analysis_results import (
    AnalysisCycle,
    NativeEvidence,
    SymbolRecovery,
    SymbolRequest,
    auxiliary_gap_result,
    data_gap_document,
    disclose_optional_quant_gaps,
)
from domain_packs.finance_ashare.subagents.uzi_analysis_review import (
    historical_pit_snapshot_rows,
    profile_integrity_report,
)
from domain_packs.finance_ashare.subagents.uzi_analysis_stages import (
    notify_progress,
    provider_available,
)
from domain_packs.finance_ashare.subagents.uzi_analysis_workflow import (
    snapshot_rows_for_symbol,
)
from domain_packs.finance_ashare.subagents.uzi_llm_support import (
    EXHAUSTED_MODEL_FAILURES,
    UziStageFailures,
    check_uzi_request_control,
    execution_failure_records,
    model_failure_record,
    with_uzi_request_control,
)
from domain_packs.finance_ashare.subagents.uzi_recovery import (
    recovery_content_hash,
    repairable_output_failures,
)
from domain_packs.finance_ashare.subagents.uzi_skill_completion import (
    pending_native_warnings,
)
from domain_packs.finance_ashare.subagents.uzi_stage_progress import (
    WorkflowStageProgress,
)
from domain_packs.finance_ashare.vendor.uzi_3_9_2.runtime import (
    UZI_SOURCE_COMMIT,
)
from research_system.runtime.event_store import record_runtime_failure


def qualitative_research_context(
    qualitative: dict[str, object] | None,
    *,
    dimension_keys: tuple[str, ...] | None = None,
) -> dict[str, object]:
    """Keep executed research separate from the original numeric authority."""
    source = parse_section(qualitative)
    dimensions = dict(parse_section(source.get("qualitative_deep_dive")))
    selected = {
        key: deepcopy(value)
        for key, value in dimensions.items()
        if key in QUALITATIVE_KEYS and (dimension_keys is None or key in dimension_keys)
    }
    if not selected:
        return {}
    execution = dict(parse_section(source.get("qualitative_agent_execution")))
    return {
        "execution": {
            "status": str(execution.get("status") or "unknown"),
            "agent_reviewed": execution.get("agent_reviewed") is True,
        },
        "qualitative_deep_dive": selected,
    }


def apply_qualitative_commentary(agent_analysis: dict[str, object]) -> None:
    qualitative = dict(parse_section(agent_analysis.get("qualitative_deep_dive")))
    commentary = dict(parse_section(agent_analysis.get("dim_commentary")))
    for key in QUALITATIVE_KEYS:
        row = qualitative.get(key)
        if not isinstance(row, dict) or not (
            row.get("evidence") or row.get("disclosures")
        ):
            continue
        evidence = parse_records(row.get("evidence"))
        urls = list(
            dict.fromkeys(str(item["url"]) for item in evidence if item.get("url"))
        )
        disclosure_rows = [*evidence, *parse_records(row.get("disclosures"))]
        disclosed = [
            str(item.get("finding") or "")
            for item in disclosure_rows
            if str(item.get("source") or "").strip().lower() == "unknown"
        ]
        statement = str(row.get("conclusion") or "").strip()
        if urls:
            statement += " 证据：" + "；".join(urls)
        if disclosed:
            statement += " 未核实/缺口：" + "；".join(disclosed)
        commentary[key] = statement
    agent_analysis["dim_commentary"] = commentary


@dataclass(frozen=True)
class AnalysisSteps:
    prepare: Callable[..., NativeComputation]
    research: Callable[..., dict[str, object]]
    overrides: Callable[..., dict[str, object]]
    generate: Callable[..., dict[str, object] | None]
    validate: Callable[[dict[str, object]], list[dict[str, object]]]
    review: Callable[..., dict[str, object]]
    acknowledge: Callable[..., dict[str, object]]


def _prepare_evidence(
    snapshot_rows: list[dict[str, object]], request: SymbolRequest, steps: AnalysisSteps
) -> NativeEvidence:
    initialize_native_imports()
    symbol_snapshot_rows = snapshot_rows_for_symbol(snapshot_rows, request.symbol)
    historical_pit = historical_pit_snapshot_rows(symbol_snapshot_rows)
    raw = build_uzi_raw(symbol_snapshot_rows, request.symbol)
    data_integrity = importlib.import_module("lib.data_integrity")
    enabled_dimension_keys = set(
        workflow_dimension_keys(
            request.profile,
            full_agent_workflow=request.full_agent_workflow,
        )
    )
    integrity = profile_integrity_report(
        raw,
        data_integrity.validate(raw),
        enabled_dimension_keys=enabled_dimension_keys,
    )
    raw["_integrity"] = integrity
    recovery_tasks = data_integrity.generate_recovery_tasks(raw, integrity)

    evidence = NativeEvidence(
        symbol_snapshot_rows, historical_pit, raw, integrity, recovery_tasks
    )
    try:
        prepared = steps.prepare(
            evidence.raw, profile=request.profile, school=request.school
        )
        evidence.raw = prepared["raw_after_derivation"]
        evidence.features = prepared["features"]
        evidence.dimensions = prepared["dimensions"]
        evidence.panel = prepared["panel"]
        evidence.computation_diagnostics = prepared["host_checks"]
    except Exception as exc:  # noqa: BLE001 - The upstream native computation has its own structured failure result.
        record_runtime_failure("uzi.compute", exc)
        evidence.computation_error = f"{exc.__class__.__name__}:{str(exc)[:500]}"
        evidence.features = {}
        evidence.dimensions = {}
        evidence.panel = {}
    return evidence


def _probe_auxiliary(
    request: SymbolRequest, evidence: NativeEvidence, rule_panel: dict[str, object]
) -> dict[str, object] | None:
    if request.auxiliary_input is None:
        evidence.computation_diagnostics["native_quant_auxiliary"] = {
            "status": "legacy_not_fixed",
            "limitation": "旧输入未固定该辅助响应；保持旧回放规则，不宣称真实辅助数据覆盖完整",
        }

    if not evidence.computation_error and request.auxiliary_input is not None:
        # Resolve only dependencies the native synthesis actually requests.
        # Invalid frozen identities stop before Agent work; optional source
        # gaps follow native helper fallbacks and are disclosed separately.
        # This probe never selects newer DB evidence or changes any score.
        from research_system.market_data.quant_auxiliary import QuantAuxiliaryInputError

        try:
            diagnostics: dict[str, object] = {}
            synthesize_native(
                evidence.raw,
                evidence.dimensions,
                rule_panel,
                agent_analysis=None,
                profile=request.profile,
                school=request.school,
                auxiliary_input=request.auxiliary_input,
                auxiliary_diagnostics=diagnostics,
            )
            evidence.computation_diagnostics["native_quant_auxiliary"] = diagnostics
        except QuantAuxiliaryInputError as exc:
            return auxiliary_gap_result(
                request.symbol,
                profile=request.profile,
                raw=evidence.raw,
                dimensions=evidence.dimensions,
                panel=evidence.panel,
                exc=exc,
                recovery_history=request.recovery_history,
            )

    return None


def analyze_symbol(
    snapshot_rows: list[dict[str, object]], request: SymbolRequest, steps: AnalysisSteps
) -> dict[str, object]:
    evidence = _prepare_evidence(snapshot_rows, request, steps)
    rule_panel = deepcopy(evidence.panel)
    gap = _probe_auxiliary(request, evidence, rule_panel)
    if gap is not None:
        return gap
    # Fixed evidence is hashed once, before model work, not copied into every
    # graph/recovery event. Facts and PIT provenance are never stripped here.
    recovery_input_hash = recovery_content_hash(
        {
            "raw": evidence.raw,
            "snapshots": evidence.symbol_snapshot_rows,
            "auxiliary_input": request.auxiliary_input,
            "source_commit": UZI_SOURCE_COMMIT,
            "profile": request.profile,
            "school": request.school,
            "full_agent_workflow": request.full_agent_workflow,
        }
    )
    return _SymbolAnalysis(
        request, evidence, steps, rule_panel, SymbolRecovery(recovery_input_hash)
    ).run()


def _require_prerequisites(failures: list[dict[str, object]]) -> None:
    # Research gaps remain disclosable. An invalid output or exhausted budget must stop downstream model calls.
    if repairable_output_failures(failures) or any(
        row["kind"] in {*EXHAUSTED_MODEL_FAILURES, "pipeline_failure"}
        for row in failures
    ):
        raise UziStageFailures(failures)


@dataclass
class _SymbolAnalysis:
    request: SymbolRequest
    evidence: NativeEvidence
    steps: AnalysisSteps
    rule_panel: dict[str, object]
    recovery: SymbolRecovery
    roleplay_required: bool = field(init=False)
    qualitative_required: bool = field(init=False)

    def __post_init__(self) -> None:
        self.roleplay_required = (
            self.request.full_agent_workflow or self.request.profile == "deep"
        )
        self.qualitative_required = (
            self.request.full_agent_workflow
            or self.request.profile in {"medium", "deep"}
        )

    def run(self) -> dict[str, object]:
        analysis_cycle = 0
        while True:
            check_uzi_request_control(
                self.request.cancellation, self.request.deadline_at
            )
            analysis_cycle += 1
            cycle = self._start_cycle(analysis_cycle)
            if not self.evidence.computation_error:
                try:
                    self._run_stages(cycle)
                except Exception as exc:  # noqa: BLE001 - Each analysis stage owns its recovery budget and diagnostics.
                    record_runtime_failure("uzi.agent_stage", exc)
                    self.recovery.failed_stage(exc, cycle, self.request)
                self._synthesize(cycle)
            self._check_delivery(cycle)
            if not self.recovery.should_retry(self.request, cycle):
                return cycle.result(self.request, self.evidence)

    def _start_cycle(self, analysis_cycle: int) -> AnalysisCycle:
        workflow_progress = WorkflowStageProgress(
            self.request.progress_callback,
            totals={
                "qualitative": 3 if self.qualitative_required else 0,
                "roleplay": native_roleplay_group_count(
                    self.rule_panel, school=self.request.school
                )
                if self.roleplay_required
                else 0,
                "analysis": math.ceil(
                    len(
                        workflow_dimension_keys(
                            self.request.profile,
                            full_agent_workflow=self.request.full_agent_workflow,
                        )
                    )
                    / 5
                )
                + 5,
            },
        )
        notify_progress(
            self.request.progress_callback,
            current_action=f"UZI 第 {analysis_cycle} 轮：生成结构化 Agent 分析",
            next_action="逐批生成维度评论、结论和买入区间",
            progress_percent=5,
            stage="analysis_cycle",
            cycle=analysis_cycle,
        )
        return AnalysisCycle(
            workflow_progress,
            analysis_cycle,
            self.recovery.reusable_agent_analysis is not None,
            {
                "required": self.roleplay_required,
                "status": "not_requested",
                "agent_reviewed": False,
            },
            {
                "required": self.qualitative_required,
                "status": "not_requested",
                "agent_reviewed": False,
            },
        )

    def _run_stages(self, cycle: AnalysisCycle) -> None:
        research_progress = cycle.workflow_progress.phase("qualitative")
        role_progress = cycle.workflow_progress.phase("roleplay")
        analysis_progress = cycle.workflow_progress.phase("analysis")
        cycle.roleplay_result = {
            "roleplay": deepcopy(self.recovery.reusable_roleplay)
            if self.recovery.reusable_roleplay is not None
            else cycle.roleplay,
            "per_investor_override": deepcopy(self.recovery.reusable_panel_overrides)
            if self.recovery.reusable_panel_overrides is not None
            else {},
        }
        cycle.qualitative = (
            deepcopy(self.recovery.reusable_qualitative)
            if self.recovery.reusable_qualitative is not None
            else {}
        )

        self._research(cycle, research_progress)
        panel_overrides = self._roleplay(cycle, role_progress)
        self._validate_prerequisites(cycle, panel_overrides)
        self._narrate(cycle, analysis_progress, panel_overrides)

    def _research(
        self, cycle: AnalysisCycle, research_progress: ProgressCallback
    ) -> None:
        if self.qualitative_required and self.recovery.reusable_qualitative is not None:
            research_progress(
                {
                    "completed_stages": 3,
                    "stage_total": 3,
                    "cache_hit": True,
                    "cache_reason": "validated_same_cycle_input",
                    "cycle": cycle.analysis_cycle,
                    "current_action": "复用已完成的三组研究",
                    "stage_phase": "validated",
                }
            )

        # Task3 consumes the actual Task2.5 findings. Parallelize
        # within each native group wave, not across this dependency.
        if self.qualitative_required and self.recovery.reusable_qualitative is None:
            try:
                notify_progress(
                    research_progress,
                    current_action=f"UZI 第 {cycle.analysis_cycle} 轮：并行执行三组六维定性研究",
                    next_action="将实际研究结果交给评委分组，再生成综合研判",
                    progress_percent=8,
                    stage="full_agent_prerequisites",
                    cycle=cycle.analysis_cycle,
                )
                cycle.qualitative = dict(
                    self.steps.research(
                        {},
                        snapshot_rows=self.evidence.symbol_snapshot_rows,
                        llm_provider=with_uzi_request_control(
                            self.request.llm_provider,
                            progress_callback=research_progress,
                        ),
                        cancellation=self.request.cancellation,
                        progress_callback=research_progress,
                        analysis_cycle=cycle.analysis_cycle,
                        repair_feedback=self.recovery.qualitative_retry_feedback,
                        research_profile=self.request.profile,
                        previous_failures=self.recovery.qualitative_failures,
                    )
                )
            except Exception as exc:  # noqa: BLE001 - The qualitative stage must preserve prior native computation.
                record_runtime_failure("uzi.qualitative", exc)
                cycle.qualitative = {
                    "qualitative_agent_execution": {
                        "required": True,
                        "status": "failed",
                        "agent_reviewed": False,
                        "error": f"{exc.__class__.__name__}:{str(exc)[:300]}",
                        "failure_records": [
                            model_failure_record(exc, stage="qualitative")
                        ],
                    },
                    "qualitative_deep_dive": {},
                }

        check_uzi_request_control(self.request.cancellation, self.request.deadline_at)
        cycle.qualitative_execution = dict(
            parse_section(cycle.qualitative.get("qualitative_agent_execution"))
            or cycle.qualitative_execution
        )
        self.recovery.qualitative_failures = execution_failure_records(
            cycle.qualitative_execution, stage="qualitative"
        )
        _require_prerequisites(self.recovery.qualitative_failures)

    def _roleplay(
        self, cycle: AnalysisCycle, role_progress: ProgressCallback
    ) -> dict[str, object]:
        roleplay_research_context = qualitative_research_context(cycle.qualitative)
        if (
            roleplay_research_context
            != self.recovery.reusable_roleplay_research_context
        ):
            self.recovery.reusable_roleplay = None
            self.recovery.reusable_panel_overrides = None
            cycle.roleplay_result = {
                "roleplay": cycle.roleplay,
                "per_investor_override": {},
            }
        if self.roleplay_required and self.recovery.reusable_roleplay is None:
            self._request_overrides(cycle, role_progress, roleplay_research_context)
        elif self.roleplay_required:
            role_progress(
                {
                    "completed_stages": cycle.workflow_progress.totals["roleplay"],
                    "cache_hit": True,
                    "cache_reason": "validated_same_research_input",
                    "current_action": "复用已校验且研究输入未变的评委结果",
                    "cycle": cycle.analysis_cycle,
                    "stage_phase": "validated",
                }
            )

        if self.roleplay_required:
            cycle.roleplay = dict(parse_section(cycle.roleplay_result.get("roleplay")))
            self.recovery.roleplay_failures = execution_failure_records(
                cycle.roleplay, stage="roleplay"
            )
            panel_overrides = dict(
                parse_section(cycle.roleplay_result.get("per_investor_override"))
            )
            if (
                cycle.roleplay.get("status") == "completed"
                and cycle.roleplay.get("agent_reviewed") is True
            ):
                self.recovery.reusable_roleplay = deepcopy(cycle.roleplay)
                self.recovery.reusable_panel_overrides = deepcopy(panel_overrides)
                self.recovery.reusable_roleplay_research_context = deepcopy(
                    roleplay_research_context
                )
        else:
            panel_overrides = {}

        return panel_overrides

    def _validate_prerequisites(
        self, cycle: AnalysisCycle, panel_overrides: dict[str, object]
    ) -> None:
        if self.qualitative_required:
            if not cycle.qualitative.get("qualitative_agent_execution"):
                cycle.qualitative_execution = {}
                self.recovery.qualitative_failures = []
            if (
                cycle.qualitative_execution.get("status") == "completed"
                and cycle.qualitative_execution.get("agent_reviewed") is True
            ):
                self.recovery.reusable_qualitative = deepcopy(cycle.qualitative)

        # Keep concurrent causes separate. A spent group's budget is
        # not renewed, but it must not suppress another group's output
        # repair. The caller's actual deadline/cancellation is global.
        check_uzi_request_control(self.request.cancellation, self.request.deadline_at)
        prerequisite_failures = [
            *self.recovery.roleplay_failures,
            *self.recovery.qualitative_failures,
        ]
        _require_prerequisites(prerequisite_failures)
        if panel_overrides:
            try:
                validate_native_panel_overrides(
                    self.rule_panel,
                    panel_overrides,
                    profile=self.request.profile,
                    school=self.request.school,
                )
            except ValueError as exc:
                self.recovery.reusable_roleplay = None
                self.recovery.reusable_panel_overrides = None
                failure = model_failure_record(exc, stage="roleplay")
                failure["kind"] = "agent_content_invalid"
                cycle.roleplay["status"] = "incomplete"
                cycle.roleplay["agent_reviewed"] = False
                cycle.roleplay["failure_records"] = [failure]
                raise UziStageFailures([failure]) from exc

    def _narrate(
        self,
        cycle: AnalysisCycle,
        analysis_progress: ProgressCallback,
        panel_overrides: dict[str, object],
    ) -> None:
        analysis_panel = (
            native_panel_with_overrides(
                self.rule_panel,
                panel_overrides,
            )
            if panel_overrides
            else self.rule_panel
        )
        research_context = qualitative_research_context(cycle.qualitative)
        if research_context != self.recovery.reusable_research_context:
            # The research may be partial and still useful. Refresh
            # downstream analysis when its context changes; individual
            # unchanged dimension stages retain their own cache hits.
            self.recovery.reusable_agent_analysis = None
            cycle.reused_agent_analysis = False
        if self.recovery.reusable_agent_analysis is None:
            analysis_progress(
                {
                    "current_action": "生成维度评论、综合研判与买入区间",
                    "stage": "agent_analysis",
                    "completed_stages": 0,
                    "cycle": cycle.analysis_cycle,
                }
            )
            narrative = self.steps.generate(
                self.evidence.raw,
                self.evidence.dimensions,
                analysis_panel,
                profile=self.request.profile,
                school=self.request.school,
                llm_provider=with_uzi_request_control(
                    self.request.llm_provider, progress_callback=analysis_progress
                ),
                recovery_tasks=self.evidence.recovery_tasks,
                review_feedback=self.recovery.review_feedback,
                progress_callback=analysis_progress,
                analysis_cycle=cycle.analysis_cycle,
                full_agent_workflow=self.request.full_agent_workflow,
                qualitative_research=cycle.qualitative,
                rule_panel=self.rule_panel,
            )
            if narrative is not None:
                self.recovery.reusable_agent_analysis = deepcopy(narrative)
                self.recovery.reusable_research_context = deepcopy(research_context)
        if self.recovery.reusable_agent_analysis is not None:
            cycle.agent_analysis = deepcopy(self.recovery.reusable_agent_analysis)
            if panel_overrides:
                cycle.agent_analysis["per_investor_override"] = panel_overrides
            if self.qualitative_required:
                cycle.agent_analysis["qualitative_deep_dive"] = dict(
                    parse_section(cycle.qualitative.get("qualitative_deep_dive"))
                )
                apply_qualitative_commentary(cycle.agent_analysis)
            cycle.agent_issues = self.steps.validate(cycle.agent_analysis)
            if cycle.reused_agent_analysis and not cycle.agent_issues:
                analysis_progress(
                    {
                        "completed_stages": cycle.workflow_progress.totals["analysis"],
                        "cache_hit": True,
                        "cache_reason": "revalidated_unchanged_analysis",
                        "current_action": "复用并重新校验已有综合分析",
                        "cycle": cycle.analysis_cycle,
                        "stage_phase": "validated",
                    }
                )

    def _synthesize(self, cycle: AnalysisCycle) -> None:
        final_auxiliary_diagnostics: dict[str, object] = {}
        self.evidence.panel, cycle.synthesis = synthesize_native(
            self.evidence.raw,
            self.evidence.dimensions,
            self.rule_panel,
            agent_analysis=cycle.agent_analysis,
            profile=self.request.profile,
            school=self.request.school,
            auxiliary_input=self.request.auxiliary_input,
            auxiliary_diagnostics=final_auxiliary_diagnostics,
        )
        if self.request.auxiliary_input is not None:
            self.evidence.computation_diagnostics["native_quant_auxiliary"] = (
                final_auxiliary_diagnostics
            )
        cycle.synthesis["data_gaps"] = data_gap_document(
            self.evidence.recovery_tasks,
            cycle.agent_analysis,
            self.evidence.integrity,
            self.evidence.raw,
            snapshot_rows=self.evidence.symbol_snapshot_rows,
        )
        disclose_optional_quant_gaps(cycle.synthesis, final_auxiliary_diagnostics)

    def _review(self, cycle: AnalysisCycle) -> None:
        cycle.review = self.steps.review(
            symbol=self.request.symbol,
            profile=self.request.profile,
            school=self.request.school,
            raw=self.evidence.raw,
            dimensions=self.evidence.dimensions,
            panel=self.evidence.panel,
            synthesis=cycle.synthesis,
            agent_analysis=cycle.agent_analysis,
            agent_validation_issues=cycle.agent_issues,
            roleplay=cycle.roleplay,
            qualitative_execution=cycle.qualitative_execution,
            computation_error=self.evidence.computation_error,
            full_agent_workflow=self.request.full_agent_workflow,
            historical_pit=self.evidence.historical_pit,
        )

    def _check_delivery(self, cycle: AnalysisCycle) -> None:
        self._review(cycle)
        # A frozen source gap cannot be repaired in this report, but it must
        # not prevent the independent SKILL warning-disclosure step. Invalid
        # Agent output/computation still needs repair before acknowledgement.
        if (
            self.request.full_agent_workflow
            and cycle.agent_analysis
            and pending_native_warnings(
                dict(parse_section(cycle.review.get("native_python_review"))),
                cycle.agent_analysis,
            )
            and not any(
                row.get("severity") == "critical"
                and row.get("category") != "data"
                and row.get("dim") != "review_acknowledged"
                for row in cast(
                    list[dict[str, object]], parse_values(cycle.review.get("issues"))
                )
            )
            and provider_available(self.request.llm_provider)
        ):
            try:
                cycle.agent_analysis = self.steps.acknowledge(
                    cycle.agent_analysis,
                    cycle.review["native_python_review"],
                    llm_provider=self.request.llm_provider,
                    symbol=self.request.symbol,
                    profile=self.request.profile,
                    input_hash=self.recovery.recovery_input_hash,
                    progress_callback=self.request.progress_callback,
                    analysis_cycle=cycle.analysis_cycle,
                )
            except Exception as exc:  # noqa: BLE001 - A warning review failure must not erase the completed analysis.
                record_runtime_failure("uzi.warning_review", exc)
                check_uzi_request_control(
                    self.request.cancellation, self.request.deadline_at
                )
                cycle.warning_review_failed = True
                failures = (
                    exc.failures
                    if isinstance(exc, UziStageFailures)
                    else [model_failure_record(exc, stage="native_warning_review")]
                )
                cycle.agent_issues.append(
                    {
                        "severity": "error",
                        "field": "review_acknowledged",
                        "message": "原生 warning 的 Agent 披露步骤未完成",
                        "suggestion": "仅恢复 warning 披露，不重跑已完成研究或评分",
                        "failure_records": failures,
                    }
                )
            # Re-run the unchanged native CHECKS against the actual Agent
            # revision. Acknowledgement does not clear native warnings and is
            # not a price/panel/raw edit requiring a different synthesis.
            self._review(cycle)

    def _request_overrides(
        self,
        cycle: AnalysisCycle,
        role_progress: ProgressCallback,
        roleplay_research_context: dict[str, object],
    ) -> None:
        try:
            role_progress(
                {
                    "current_action": "执行原生评委分组；逐组校验后计入完成度",
                    "stage": "roleplay",
                    "completed_stages": 0,
                    "cycle": cycle.analysis_cycle,
                }
            )
            cycle.roleplay_result = dict(
                self.steps.overrides(
                    self.rule_panel,
                    features=self.evidence.features,
                    llm_provider=with_uzi_request_control(
                        self.request.llm_provider, progress_callback=role_progress
                    ),
                    cancellation=self.request.cancellation,
                    school=self.request.school,
                    profile=self.request.profile,
                    required=True,
                    previous_failures=self.recovery.roleplay_failures,
                    research_context=deepcopy(roleplay_research_context),
                    raw=self.evidence.raw,
                    progress_callback=role_progress,
                )
            )
        except Exception as exc:  # noqa: BLE001 - A roleplay failure belongs to the assigned stage.
            record_runtime_failure("uzi.roleplay", exc)
            cycle.roleplay_result = {
                "roleplay": {
                    "required": True,
                    "status": "failed",
                    "agent_reviewed": False,
                    "error": f"{exc.__class__.__name__}:{str(exc)[:300]}",
                    "failure_records": [model_failure_record(exc, stage="roleplay")],
                },
                "per_investor_override": {},
            }
