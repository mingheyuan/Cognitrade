from __future__ import annotations

import logging
from collections.abc import Mapping
from copy import deepcopy
from dataclasses import dataclass, field
from threading import Event
from typing import (
    TYPE_CHECKING,
    TypedDict,
    cast,
)

from domain_packs.finance_ashare.subagents.runtime_inputs import (
    parse_mapping,
    parse_records,
    parse_section,
    parse_values,
)
from domain_packs.finance_ashare.subagents.uzi_llm_support import (
    EXHAUSTED_MODEL_FAILURES,
    UziStageFailures,
    check_uzi_request_control,
    model_failure_record,
)
from domain_packs.finance_ashare.subagents.uzi_recovery import (
    recovery_progress_state,
)
from domain_packs.finance_ashare.subagents.uzi_stage_progress import (
    WorkflowStageProgress,
)

if TYPE_CHECKING:
    from research_system.market_data.quant_auxiliary import QuantAuxiliaryInputError
_LOGGER = logging.getLogger("uvicorn.error")
from domain_packs.finance_ashare.subagents.uzi_analysis_panel import (
    scoring_excluded_dimensions,
)
from domain_packs.finance_ashare.subagents.uzi_analysis_payloads import (
    DIMENSION_KEYS,
    ProgressCallback,
)
from domain_packs.finance_ashare.subagents.uzi_analysis_review import (
    historical_qualitative_evidence_unavailable,
)
from domain_packs.finance_ashare.subagents.uzi_analysis_stages import (
    agent_failure_kind,
    agent_repairable,
    notify_progress,
    safe_error_detail,
)


class GapDocument(TypedDict):
    tasks: list[dict[str, object]]
    total_gaps: int


def _failure_records(error_type: str, exc: Exception | None) -> list[dict[str, object]]:
    from pydantic import ValidationError

    from domain_packs.finance_ashare.subagents.uzi_llm_support import (
        collect_exception_chain,
    )
    from research_system.runtime.providers.errors import StructuredOutputError

    if isinstance(exc, UziStageFailures):
        failures = deepcopy(exc.failures)
    elif exc is not None:
        failure = model_failure_record(exc, stage="native_pipeline")
        if failure["kind"] == "agent_content_invalid" and not any(
            isinstance(cause, (ValidationError, StructuredOutputError))
            for cause in collect_exception_chain(exc)
        ):
            # An outer calculation/programming exception is not evidence of
            # malformed model output. Inspect the pipeline instead of asking
            # a model to repair unchanged input or running the whole stock.
            failure["kind"] = "pipeline_failure"
        failures = [failure]
    else:
        failures = [
            {
                "stage": "native_pipeline",
                "error_type": error_type,
                "kind": "source_gap"
                if error_type == "RootCollectionError"
                else "pipeline_failure",
            }
        ]
    return failures


def failed_symbol_analysis(
    symbol: str,
    *,
    profile: str,
    exc: Exception | None = None,
    failure_type: str | None = None,
    recovery_history: list[dict[str, object]],
) -> dict[str, object]:
    """Represent one failed native pipeline without discarding peer results."""

    error_type = str(
        failure_type or (exc.__class__.__name__ if exc else "AnalysisError")
    )
    failures = _failure_records(error_type, exc)
    issue = f"{symbol} UZI pipeline failed: {error_type}"
    return {
        "symbol": symbol,
        "raw": {"ticker": symbol, "dimensions": {}},
        "dimensions": {"dimensions": {}},
        "panel": {},
        "synthesis": {},
        "self_review": {
            "profile": profile,
            "result_scope": "combined_delivery_gate",
            "report_allowed": False,
            "critical_count": 1,
            "warning_count": 0,
            "passed": False,
            "issues": [
                {
                    "severity": "critical",
                    "category": "agent-os-boundary",
                    "dim": "pipeline",
                    "issue": issue,
                    "failure_records": deepcopy(failures),
                    "suggested_fix": "检查执行失败原因，仅恢复受影响阶段；确认属于数据缺口后再显式补采",
                }
            ],
            "native_python_review": {"status": "not_run"},
            "native_skill_completion": {"status": "incomplete"},
            "execution_status": {
                "status": "failed",
                "failure_records": deepcopy(failures),
            },
            "frozen_input_safety": {"status": "not_evaluated_here"},
        },
        "report_allowed": False,
        "quality_status": "data_gap",
        "computation_error": (
            f"{error_type}: {safe_error_detail(exc) or 'analysis_unavailable'}"
            if exc is not None
            else f"{error_type}: analysis_unavailable"
        ),
        "recovery_history": recovery_history,
    }


def auxiliary_gap_result(
    symbol: str,
    *,
    profile: str,
    raw: dict[str, object],
    dimensions: dict[str, object],
    panel: dict[str, object],
    exc: QuantAuxiliaryInputError,
    recovery_history: list[dict[str, object]],
) -> dict[str, object]:
    """Missing frozen auxiliary facts are not native criticals or LLM failures."""
    code = str(exc.code)
    requests = list(exc.missing_requests)
    failure = {
        "stage": "native_quant_auxiliary",
        "kind": "source_gap",
        "error_type": exc.__class__.__name__,
    }
    return {
        "symbol": symbol,
        "raw": raw,
        "dimensions": dimensions,
        "panel": panel,
        "synthesis": {},
        "report_allowed": False,
        "quality_status": "data_gap",
        "recovery_history": recovery_history,
        "self_review": {
            "profile": profile,
            "result_scope": "combined_delivery_gate",
            "report_allowed": False,
            "critical_count": 1,
            "warning_count": 0,
            "passed": False,
            "issues": [
                {
                    "severity": "critical",
                    "category": "frozen-input-dependency",
                    "dim": "6_fund_holders",
                    "issue": "原生量化综合所需辅助输入未固定或不可用",
                    "evidence": code,
                    "failure_records": [failure],
                    "suggested_fix": "在数据中心显式补采所列辅助请求，再创建新 Manifest；报告不联网补取",
                }
            ],
            "native_python_review": {"status": "not_run"},
            "native_skill_completion": {"status": "not_started"},
            "execution_status": {"status": "not_started"},
            "frozen_input_safety": {"status": "not_evaluated_here"},
            "input_dependencies": {
                "status": "unassessed",
                "reason_codes": [code],
                "missing_requests": requests,
                "missing_request_count": len(requests),
            },
        },
    }


def data_gap_document(
    tasks: list[dict[str, object]],
    agent_analysis: dict[str, object] | None,
    integrity: dict[str, object],
    raw: dict[str, object],
    *,
    snapshot_rows: list[dict[str, object]] | None = None,
) -> dict[str, object]:
    acks = dict(
        parse_section(parse_section(agent_analysis).get("data_gap_acknowledged"))
    )
    rendered = []
    for task in tasks:
        row = deepcopy(task)
        key = f"{row.get('dim')}.{row.get('field')}"
        if key in acks or cast(str, row.get("dim")) in acks:
            row["status"] = "acknowledged"
            row["agent_note"] = acks.get(key, acks.get(cast(str, row.get("dim")), ""))
        rendered.append(row)
    _add_historical_disclosures(rendered, raw, snapshot_rows)
    return {
        "coverage_pct": integrity.get("coverage_pct", 0),
        "total_gaps": len(rendered),
        "unresolved": sum(row.get("status") == "pending" for row in rendered),
        "historically_unavailable": sum(
            row.get("status") == "historically_unavailable" for row in rendered
        ),
        "tasks": rendered,
    }


def _add_historical_disclosures(
    rendered: list[dict[str, object]],
    raw: dict[str, object],
    snapshot_rows: list[dict[str, object]] | None,
) -> None:
    raw_dimensions = dict(parse_section(raw.get("dimensions")))
    disclosures = {
        dimension: dict(
            parse_section(
                parse_section(raw_dimensions.get(dimension)).get("_degradation")
            )
        )
        for dimension in scoring_excluded_dimensions(raw)
    }
    for snapshot in snapshot_rows if snapshot_rows is not None else ():
        degradation = parse_mapping(
            parse_section(snapshot.get("query_manifest")).get("degradation")
        )
        if not degradation:
            continue
        dimension = next(
            (
                key
                for key in DIMENSION_KEYS
                if key.split("_", 1)[1] == snapshot.get("snapshot_type")
            ),
            None,
        )
        if dimension:
            disclosures[dimension] = degradation
    for dimension, degradation in sorted(disclosures.items()):
        native = parse_section(raw_dimensions.get(dimension))
        annotated = False
        # Disclosure is separate from native scoring and check severity.
        # Annotate an existing gap too; do not hide it behind an Agent ack.
        for row in rendered:
            if row.get("dim") == dimension:
                row["historically_unavailable"] = True
                row["status"] = "historically_unavailable"
                annotated = True
        if annotated:
            continue
        rendered.append(
            {
                "dim": dimension,
                "field": "historical_source",
                "label": degradation.get("message")
                or "目标日历史数据不可恢复，未使用当前值替代",
                "severity": "warning",
                "suggested_actions": [
                    "如取得目标日可审计证据，重新采集该维度并生成新 Bundle"
                ],
                "status": "historically_unavailable",
                "reason_code": degradation.get("reason_code")
                or native.get("error")
                or "historical_unavailable",
                "historically_unavailable": True,
            }
        )


def disclose_optional_quant_gaps(
    synthesis: dict[str, object], diagnostics: dict[str, object]
) -> None:
    """Host disclosure only; do not turn an optional native branch into a gate."""
    unavailable = diagnostics.get("unavailable_responses")
    if not unavailable:
        return
    gaps = cast(GapDocument, synthesis["data_gaps"])
    gaps["tasks"].append(
        {
            "dim": "6_fund_holders",
            "field": "native_quant_auxiliary",
            "label": "量化基金风格辅助数据不完整，已按原生 UZI 容错继续；未识别到量化风格不代表确认没有量化基金持仓。",
            "severity": "warning",
            "status": "unavailable",
            "report_blocking": False,
            "reason_code": "native_quant_optional_source_unavailable",
            "unavailable_responses": deepcopy(unavailable),
            "suggested_actions": [
                "可在数据中心显式补采可取得的历史辅助证据，再创建新报告版本；不得用当前数据回填历史。"
            ],
        }
    )
    gaps["total_gaps"] = len(gaps["tasks"])


def merge_self_review_warnings(
    synthesis: dict[str, object],
    review: dict[str, object],
) -> None:
    """Feed allowed warnings into UZI's own orange data-gap banner."""

    if not synthesis:
        return
    data_gaps = dict(parse_section(synthesis.get("data_gaps")))
    tasks = [dict(row) for row in parse_records(data_gaps.get("tasks"))]
    for issue in parse_records(review.get("issues")):
        if issue.get("severity") != "warning":
            continue
        tasks.append(
            {
                "dim": str(issue.get("dim") or "self_review"),
                "field": "self_review_warning",
                "label": str(issue.get("issue") or "UZI 自审警告"),
                "severity": "warning",
                "suggested_actions": [str(issue.get("suggested_fix") or "复核该警告")],
                "status": "warning",
            }
        )
    data_gaps["tasks"] = tasks
    data_gaps["total_gaps"] = len(tasks)
    data_gaps["unresolved"] = sum(row.get("status") == "pending" for row in tasks)
    synthesis["data_gaps"] = data_gaps


@dataclass(frozen=True)
class SymbolRequest:
    symbol: str
    profile: str
    school: str | None
    llm_provider: object
    cancellation: Event | None
    deadline_at: float | None
    recovery_history: list[dict[str, object]]
    progress_callback: ProgressCallback | None
    full_agent_workflow: bool
    auxiliary_input: dict[str, object] | None


@dataclass
class NativeEvidence:
    symbol_snapshot_rows: list[dict[str, object]]
    historical_pit: bool
    raw: dict[str, object]
    integrity: dict[str, object]
    recovery_tasks: list[dict[str, object]]
    features: dict[str, object] = field(default_factory=dict)
    dimensions: dict[str, object] = field(default_factory=dict)
    panel: dict[str, object] = field(default_factory=dict)
    computation_error: str | None = None
    computation_diagnostics: dict[str, object] = field(default_factory=dict)


@dataclass
class AnalysisCycle:
    workflow_progress: WorkflowStageProgress
    analysis_cycle: int
    reused_agent_analysis: bool
    roleplay: dict[str, object]
    qualitative_execution: dict[str, object]
    agent_analysis: dict[str, object] | None = None
    agent_issues: list[dict[str, object]] = field(default_factory=list)
    synthesis: dict[str, object] = field(default_factory=dict)
    review: dict[str, object] = field(default_factory=dict)
    qualitative: dict[str, object] = field(default_factory=dict)
    roleplay_result: dict[str, object] = field(default_factory=dict)
    warning_review_failed: bool = False

    def publish_review(self, request: SymbolRequest) -> list[dict[str, object]]:
        notify_progress(
            request.progress_callback,
            current_action=(
                f"第 {self.analysis_cycle} 轮交付检查完成：原生自审 "
                f"{parse_section(self.review.get('native_python_review')).get('critical_count', '未记录')} 个 critical；"
                f"研究完成度 {parse_section(self.review.get('native_skill_completion')).get('status', '未记录')}；"
                f"执行 {parse_section(self.review.get('execution_status')).get('status', '未记录')}"
            ),
            next_action="分别查看原生问题与执行失败；通过交付检查后生成报告，否则仅恢复受影响阶段",
            progress_percent=96
            if int(cast(int, self.review.get("critical_count")) or 0) == 0
            else self.workflow_progress.percent,
            stage="self_review",
            cycle=self.analysis_cycle,
        )
        critical_rows = [
            row
            for row in parse_records(self.review.get("issues"))
            if row.get("severity") == "critical"
        ]
        critical_diagnostics = [
            {
                key: str(row.get(key) or "")
                for key in ("category", "dim", "issue", "evidence", "suggested_fix")
            }
            for row in critical_rows
        ]
        request.recovery_history.append(
            {
                "stage": "agent_recompute_self_review",
                "symbol": request.symbol,
                "cycle": self.analysis_cycle,
                "critical_count": len(critical_rows),
                "status": "passed" if not critical_rows else "quality_gate_blocked",
                "suggested_fixes": [
                    str(row.get("suggested_fix") or "") for row in critical_rows
                ],
                "critical_issues": critical_diagnostics,
                "reused_agent_analysis": self.reused_agent_analysis,
            }
        )
        return critical_rows

    def result(
        self, request: SymbolRequest, evidence: NativeEvidence
    ) -> dict[str, object]:
        merge_self_review_warnings(self.synthesis, self.review)
        from research_system.runtime.event_store import observe_report_gaps

        observe_report_gaps(
            request.symbol, dict(parse_section(self.synthesis.get("data_gaps")))
        )
        evidence.computation_diagnostics["host_disclosure_extensions"] = [
            {
                "path": "synthesis.data_gaps",
                "purpose": "采集缺口、冻结证据和自审 warning 的兼容披露；不是原生评分或交易信号",
                "included_in_pure_synthesis_parity": False,
            }
        ]
        return {
            "symbol": request.symbol,
            "school": request.school,
            "raw": evidence.raw,
            "dimensions": evidence.dimensions,
            "panel": evidence.panel,
            "agent_analysis": self.agent_analysis,
            "synthesis": self.synthesis,
            "integrity": evidence.integrity,
            "recovery_tasks": evidence.recovery_tasks,
            "recovery_history": request.recovery_history,
            "roleplay": self.roleplay,
            "qualitative_execution": self.qualitative_execution,
            "agent_validation_issues": self.agent_issues,
            "self_review": self.review,
            "computation_diagnostics": evidence.computation_diagnostics,
            "report_allowed": self.review["critical_count"] == 0,
            "quality_status": (
                "degraded"
                if self.review["critical_count"] == 0
                and (
                    scoring_excluded_dimensions(evidence.raw)
                    or cast(
                        Mapping[str, object],
                        evidence.computation_diagnostics.get(
                            "native_quant_auxiliary", {}
                        ),
                    ).get("status")
                    == "degraded"
                    or (
                        evidence.historical_pit
                        and historical_qualitative_evidence_unavailable(
                            self.qualitative_execution
                        )
                    )
                )
                else "available"
                if self.review["critical_count"] == 0
                else "quality_gate_blocked"
            ),
            "agent_workflow_mode": "full" if request.full_agent_workflow else "profile",
        }


@dataclass
class SymbolRecovery:
    recovery_input_hash: str
    review_feedback: list[dict[str, object]] = field(default_factory=list)
    seen_recovery_states: set[str] = field(default_factory=set)
    reusable_agent_analysis: dict[str, object] | None = None
    reusable_research_context: dict[str, object] = field(default_factory=dict)
    reusable_roleplay: dict[str, object] | None = None
    reusable_roleplay_research_context: dict[str, object] = field(default_factory=dict)
    reusable_panel_overrides: dict[str, object] | None = None
    reusable_qualitative: dict[str, object] | None = None
    qualitative_retry_feedback: list[str] = field(default_factory=list)
    roleplay_failures: list[dict[str, object]] = field(default_factory=list)
    qualitative_failures: list[dict[str, object]] = field(default_factory=list)
    # A failure earlier in the next cycle cannot replenish a spent model budget.
    exhausted_stage_failures: dict[tuple[str, str], dict[str, object]] = field(
        default_factory=dict
    )

    def failed_stage(
        self, exc: Exception, cycle: AnalysisCycle, request: SymbolRequest
    ) -> None:
        check_uzi_request_control(request.cancellation, request.deadline_at)
        failure_kind = agent_failure_kind(exc)
        current_failures = (
            exc.failures
            if isinstance(exc, UziStageFailures)
            else [model_failure_record(exc, stage="agent_analysis")]
        )
        for failure in current_failures:
            if failure.get("kind") in EXHAUSTED_MODEL_FAILURES:
                key = (str(failure.get("stage") or ""), str(failure["kind"]))
                self.exhausted_stage_failures.setdefault(key, deepcopy(failure))
        failure_records = [
            *self.exhausted_stage_failures.values(),
            *[
                row
                for row in current_failures
                if row.get("kind") not in EXHAUSTED_MODEL_FAILURES
            ],
        ]
        _LOGGER.warning(
            "UZI agent analysis cycle failed: symbol=%s profile=%s cycle=%d error=%s:%s",
            request.symbol,
            request.profile,
            cycle.analysis_cycle,
            exc.__class__.__name__,
            safe_error_detail(exc),
        )
        cycle.agent_issues = [
            {
                "severity": "error",
                "field": "agent_analysis",
                "message": (
                    f"Agent 分析生成失败：{exc.__class__.__name__}: "
                    f"{safe_error_detail(exc)}"
                ),
                "suggestion": "按自审问题修正结构化 Agent 分析后重算",
                "failure_kind": failure_kind,
                "failure_records": deepcopy(failure_records),
            }
        ]

    def should_retry(self, request: SymbolRequest, cycle: AnalysisCycle) -> bool:
        critical_rows = cycle.publish_review(request)
        if not critical_rows:
            return False
        if cycle.warning_review_failed:
            request.recovery_history[-1]["exhausted_reason"] = (
                "native_warning_review_stage_exhausted"
            )
            return False  # The bounded local stage already repaired; no whole-Agent renewal.
        progress_state = recovery_progress_state(
            input_hash=self.recovery_input_hash,
            outputs={
                "agent_analysis": cycle.agent_analysis,
                "qualitative_deep_dive": cycle.qualitative.get("qualitative_deep_dive"),
                "per_investor_override": cycle.roleplay_result.get(
                    "per_investor_override"
                ),
                "completed_research_groups": cycle.qualitative_execution.get(
                    "completed_group_count"
                ),
                "completed_roleplay_groups": cycle.roleplay.get(
                    "completed_group_count"
                ),
            },
            issues=critical_rows,
        )
        request.recovery_history[-1]["recovery_progress"] = progress_state
        if progress_state["state_hash"] in self.seen_recovery_states:
            request.recovery_history[-1]["exhausted_reason"] = (
                "unchanged_recovery_state_after_recompute"
            )
            return False
        self.seen_recovery_states.add(progress_state["state_hash"])
        if not agent_repairable(critical_rows, request.llm_provider):
            request.recovery_history[-1]["exhausted_reason"] = (
                "no_remaining_agent_recovery_action"
            )
            return False
        self._invalidate(cycle, critical_rows)
        return True

    def _invalidate(
        self, cycle: AnalysisCycle, critical_rows: list[dict[str, object]]
    ) -> None:
        if any(
            str(row.get("dim") or "") == "qualitative_deep_dive"
            for row in critical_rows
        ):
            self.qualitative_retry_feedback = list(
                dict.fromkeys(
                    [
                        *self.qualitative_retry_feedback,
                        *[
                            str(error)
                            for error in parse_values(
                                cycle.qualitative_execution.get("errors")
                            )
                            if str(error).strip()
                        ],
                    ]
                )
            )[-24:]
            self.reusable_qualitative = None
        output_critical_rows = [
            row for row in critical_rows if row.get("category") != "data"
        ]
        if any(str(row.get("dim") or "") == "panel" for row in output_critical_rows):
            # Panel narrative is downstream of role-play, so both must be
            # refreshed; validated qualitative work remains reusable.
            self.reusable_agent_analysis = None
            self.reusable_roleplay = None
            self.reusable_panel_overrides = None
        elif any(
            str(row.get("dim") or "") != "qualitative_deep_dive"
            for row in output_critical_rows
        ):
            # Narrative/dimension/buy-zone failures do not invalidate the
            # already validated persona or qualitative stages.
            self.reusable_agent_analysis = None
        self.review_feedback = critical_rows
