from __future__ import annotations

import importlib
from collections.abc import Iterable, Sequence
from copy import deepcopy
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import (
    cast,
)

from domain_packs.finance_ashare.subagents.runtime_inputs import (
    parse_records,
    parse_section,
    parse_values,
)
from domain_packs.finance_ashare.subagents.uzi_analysis_panel import (
    initialize_native_imports,
    profile_dimension_keys,
    scoring_excluded_dimensions,
    uzi_native_environment,
    workflow_dimension_keys,
)
from domain_packs.finance_ashare.subagents.uzi_llm_support import (
    execution_failure_records,
)
from domain_packs.finance_ashare.subagents.uzi_skill_completion import (
    full_skill_debate_complete,
    pending_native_warnings,
)
from domain_packs.finance_ashare.vendor.uzi_3_9_2.runtime import (
    UZI_SOURCE_COMMIT,
)
from research_system.common.records import iter_record_items
from research_system.runtime.event_store import record_runtime_failure


def profile_integrity_coverage(
    raw: dict[str, object],
    *,
    enabled_dimension_keys: set[str],
) -> tuple[float, list[dict[str, object]]]:
    """Run UZI's exact integrity predicates against the selected profile."""

    data_integrity = importlib.import_module("lib.data_integrity")
    raw_dimensions = dict(parse_section(raw.get("dimensions")))
    total = 0
    passed = 0
    missing: list[dict[str, object]] = []
    for dimension_key, path, label, critical in data_integrity.CRITICAL_CHECKS:
        if dimension_key not in enabled_dimension_keys:
            continue
        total += 1
        dimension = parse_section(raw_dimensions.get(dimension_key))
        data = parse_section(dimension.get("data"))
        value = data_integrity._get(data, path)
        if data_integrity._is_missing(value):
            missing.append(
                {
                    "dim": dimension_key,
                    "field": path,
                    "label": label,
                    "critical": bool(critical),
                }
            )
        else:
            passed += 1
    coverage = round(passed / total * 100.0, 0) if total else 100.0
    return coverage, [row for row in missing if row["critical"]]


def profile_integrity_report(
    raw: dict[str, object],
    report: dict[str, object],
    *,
    enabled_dimension_keys: set[str],
) -> dict[str, object]:
    """Scope UZI's integrity/recovery worklist to fetchers the user selected."""

    scoped = deepcopy(report)
    groups: dict[str, list[dict[str, object]]] = {}
    excluded_dimensions = scoring_excluded_dimensions(raw)
    for key in (
        "missing_critical",
        "missing_optional",
        "missing_enrichment",
        "fallback_dims",
    ):
        groups[key] = [
            dict(row)
            for row in parse_records(report.get(key))
            if str(row.get("dim") or "") in enabled_dimension_keys
        ]
    data_integrity = importlib.import_module("lib.data_integrity")
    scoped.update(groups)
    total_checks = sum(
        1
        for dimension_key, _path, _label, _critical in data_integrity.CRITICAL_CHECKS
        if dimension_key in enabled_dimension_keys
    )
    missing_checks = len(groups["missing_critical"]) + len(groups["missing_optional"])
    passed_checks = max(total_checks - missing_checks, 0)
    scoped["total_checks"] = total_checks
    scoped["passed_checks"] = passed_checks
    scoped["coverage_pct"] = (
        round(passed_checks / total_checks * 100.0, 0) if total_checks else 100.0
    )
    scoped["critical_missing"] = bool(scoped["missing_critical"])
    scoped["ok"] = (
        not scoped["critical_missing"] and len(groups["missing_enrichment"]) < 7
    )
    scoped["profile_enabled_dimensions"] = sorted(enabled_dimension_keys)
    scoped["historical_unavailable_dimensions"] = sorted(excluded_dimensions)
    scoped["degraded_dimension_count"] = len(excluded_dimensions)
    scoped["quality_status"] = "degraded" if excluded_dimensions else "available"
    return scoped


def profile_empty_dimension_issues(
    raw: dict[str, object],
    *,
    enabled_dimension_keys: set[str],
) -> list[dict[str, object]]:
    issues: list[dict[str, object]] = []
    dimensions = dict(parse_section(raw.get("dimensions")))
    enabled_numbers = {
        int(key.split("_", 1)[0])
        for key in enabled_dimension_keys
        if key.split("_", 1)[0].isdigit()
    }
    # Match native check_empty_dims: inspect every present dimension whose
    # numeric prefix is enabled. This intentionally includes 6_fund_holders
    # whenever numbered dimension 6 is active.
    for key, dimension in iter_record_items(sorted(dimensions.items())):
        prefix = key.split("_", 1)[0]
        if prefix.isdigit() and int(prefix) not in enabled_numbers:
            continue
        data = dimension.get("data")
        if data not in (None, {}, []):
            continue
        is_timeout = bool(dimension.get("_timeout"))
        error = str(dimension.get("error") or "")
        issues.append(
            {
                "severity": "warning" if is_timeout or error else "critical",
                "category": "data",
                "dim": key,
                "issue": (
                    f"维度 {key} data 为空"
                    + (" (timeout)" if is_timeout else (" (crash)" if error else ""))
                ),
                "evidence": f"_timeout={is_timeout}, error={error[:60]}",
                "suggested_fix": "Agent OS 按当前档位恢复该真实数据源后重新自审",
            }
        )
    return issues


def historical_pit_snapshot_rows(rows: Sequence[object]) -> bool:
    return any(
        str(manifest.get("pit_mode") or "") == "historical_reconstruction"
        for row in rows
        if isinstance(row, dict)
        and isinstance(manifest := row.get("query_manifest"), dict)
    )


def historical_qualitative_evidence_unavailable(
    execution: dict[str, object],
) -> bool:
    """Recognize a proven PIT evidence absence, not an Agent/transport failure."""

    if execution.get("input_gaps"):
        return True
    if str(execution.get("status") or "") != "evidence_preflight_failed":
        return False
    errors = [
        str(error).strip()
        for error in parse_values(execution.get("errors"))
        if str(error).strip()
    ]
    return bool(errors) and all(
        error.endswith(":requires_two_cited_sources") for error in errors
    )


def self_review_compatible_raw(raw: dict[str, object]) -> dict[str, object]:
    """Apply UZI's declared empty-string defaults without mutating evidence.

    Two upstream checks use ``dict.get(key, "")`` and then perform substring
    membership.  A provider can legitimately return the key with a JSON null,
    in which case Python returns ``None`` instead of the declared empty-string
    default and the check itself crashes.  Normalizing only those nullable
    string leaves preserves the exact UZI predicates; the original raw payload
    remains unchanged and data_integrity still reports the missing industry.
    """

    compatible = deepcopy(raw)
    dimensions = compatible.get("dimensions")
    if not isinstance(dimensions, dict):
        return compatible
    basic = dimensions.get("0_basic")
    if (
        isinstance(basic, dict)
        and isinstance(basic.get("data"), dict)
        and basic["data"].get("industry") is None
    ):
        basic["data"]["industry"] = ""
    industry = dimensions.get("7_industry")
    if isinstance(industry, dict) and isinstance(industry.get("data"), dict):
        metrics = industry["data"].get("cninfo_metrics")
        if isinstance(metrics, dict) and metrics.get("industry_name_match") is None:
            metrics["industry_name_match"] = ""
    valuation_models = dimensions.get("20_valuation_models")
    if isinstance(valuation_models, dict) and isinstance(
        valuation_models.get("data"), dict
    ):
        dcf = valuation_models["data"].get("dcf")
        if (
            isinstance(dcf, dict)
            and "intrinsic_value_per_share" not in dcf
            and "intrinsic_per_share" in dcf
        ):
            # UZI 3.9.4's DCF producer calls this ``intrinsic_per_share``;
            # check_valuation_sanity accidentally reads the older
            # ``intrinsic_value_per_share`` spelling.  Alias it only in the
            # self-review view so a valid native DCF is not reported as zero.
            dcf["intrinsic_value_per_share"] = dcf["intrinsic_per_share"]
    return compatible


def review_issue_summary(issues: list[dict[str, object]]) -> dict[str, object]:
    """Summarize one check owner without silently merging other boundaries."""
    return {
        "critical_count": sum(row.get("severity") == "critical" for row in issues),
        "warning_count": sum(row.get("severity") == "warning" for row in issues),
        "info_count": sum(row.get("severity") == "info" for row in issues),
        "passed": not any(row.get("severity") == "critical" for row in issues),
        "issues": deepcopy(issues),
    }


def run_native_python_review(
    *,
    symbol: str,
    profile: str,
    school: str | None,
    raw: dict[str, object],
    panel: dict[str, object],
    synthesis: dict[str, object],
    agent_analysis: dict[str, object] | None,
) -> dict[str, object]:
    """Run the pinned CHECKS on unchanged input, with native exception semantics.

    This is the in-memory equivalent of ``lib.self_review.review_all``. It
    neither reads the native cache nor adds host guards or producer-key fixes.
    The nullable/DCF compatibility view is deliberately not a native input.
    """
    initialize_native_imports()
    review_module = importlib.import_module("lib.self_review")
    review_raw = deepcopy(raw)
    ctx = {
        "ticker": symbol,
        "market": raw.get("market", "A"),
        "raw": review_raw,
        "syn": deepcopy(synthesis),
        "panel": deepcopy(panel),
        "ag": deepcopy(agent_analysis),
        "dims": parse_section(review_raw.get("dimensions")),
    }
    issues: list[dict[str, object]] = []
    with uzi_native_environment(profile=profile, school=school):
        for check in review_module.CHECKS:
            try:
                native = check(ctx)
                if native:
                    issues.extend(row.to_dict() for row in native)
            except Exception as exc:  # noqa: BLE001 - exact native review_all isolation contract
                record_runtime_failure("uzi.native_check", exc)
                # Match review_all, including its original warning text.
                issues.append(
                    review_module.Issue(
                        severity="warning",
                        category="self-check",
                        dim="review-engine",
                        issue=f"check {check.__name__} 自己炸了: {type(exc).__name__}: {str(exc)[:100]}",
                    ).to_dict()
                )
    return {
        "ticker": symbol,
        "market": raw.get("market", "A"),
        "source_commit": UZI_SOURCE_COMMIT,
        **review_issue_summary(issues),
        "checks_run": [check.__name__ for check in review_module.CHECKS],
    }


def _deduplicate_issues(
    native: Iterable[dict[str, object]], issues: list[dict[str, object]]
) -> list[dict[str, object]]:
    deduped: list[dict[str, object]] = []
    seen = set()
    for issue in [*native, *issues]:
        key = (
            issue.get("severity"),
            issue.get("dim"),
            issue.get("issue"),
            issue.get("evidence"),
        )
        if key not in seen:
            seen.add(key)
            deduped.append(issue)
    return deduped


def _stage_failures(issues: list[dict[str, object]]) -> list[dict[str, object]]:
    failure_records: list[dict[str, object]] = []
    for issue in issues:
        for failure in parse_records(issue.get("failure_records")):
            if failure not in failure_records:
                failure_records.append(deepcopy(failure))
    return failure_records


@dataclass
class DeliveryReview:
    """Collect host findings without changing the severity of any native issue."""

    symbol: str
    profile: str
    school: str | None
    raw: dict[str, object]
    agent_analysis: dict[str, object] | None
    roleplay: dict[str, object]
    qualitative_execution: dict[str, object]
    computation_error: str | None
    full_agent_workflow: bool
    historical_pit: bool
    issues: list[dict[str, object]] = field(init=False, default_factory=list)

    def _add_critical(
        self,
        dim: str,
        issue: str,
        evidence: str,
        fix: str,
        failure_records: list[dict[str, object]] | None = None,
    ) -> None:
        self.issues.append(
            {
                "severity": "critical",
                "category": "agent-os-boundary",
                "dim": dim,
                "issue": issue,
                "evidence": evidence,
                "suggested_fix": fix,
                **({"failure_records": failure_records} if failure_records else {}),
            }
        )

    def _check_analysis(
        self, native_review: dict[str, object]
    ) -> list[dict[str, object]]:
        computation_error = self.computation_error
        agent_analysis = self.agent_analysis
        full_agent_workflow = self.full_agent_workflow
        if computation_error:
            self._add_critical(
                "pipeline",
                "UZI 原生计算链失败",
                computation_error,
                "恢复缺失数据或修复计算异常后重算",
            )
        if self.agent_required and (
            not agent_analysis or agent_analysis.get("agent_reviewed") is not True
        ):
            self._add_critical(
                "agent_analysis",
                "Agent 分析缺失或未确认",
                "agent_reviewed!=true",
                "完成 Agent 分析后重算与自审",
            )
        if (
            full_agent_workflow
            and agent_analysis
            and not full_skill_debate_complete(agent_analysis)
        ):
            self._add_critical(
                "great_divide_override",
                "完整 SKILL 的三轮多空辩论未完成",
                "Task4.1 requires Agent-authored debate in full workflow",
                "仅恢复综合研判阶段，依据固定评委及事实完成三轮辩论，不改原生评分",
            )
        pending_warnings = pending_native_warnings(native_review, agent_analysis)
        if full_agent_workflow and pending_warnings:
            self._add_critical(
                "review_acknowledged",
                "完整 SKILL 尚未逐条处理原生 warning",
                f"pending_warning_count={len(pending_warnings)}; native severity unchanged",
                "只处理当前 warning 并显式说明原因；不清除原生问题，不重跑合格研究",
            )
        return pending_warnings

    @property
    def agent_required(self) -> bool:
        return self.full_agent_workflow or self.profile != "lite"

    def _check_validation(
        self, agent_validation_issues: list[dict[str, object]]
    ) -> None:
        for issue in agent_validation_issues:
            if issue.get("severity") != "error":
                continue
            if self.agent_required:
                self._add_critical(
                    str(issue.get("field") or "agent_analysis"),
                    str(issue.get("message") or "agent_analysis schema error"),
                    str(issue.get("failure_kind") or "agent_content_invalid"),
                    str(issue.get("suggestion") or "修正 Agent 分析结构后重算"),
                    failure_records=cast(
                        list[dict[str, object]] | None, issue.get("failure_records")
                    ),
                )
            else:
                self.issues.append(
                    {
                        "severity": "warning",
                        "category": "agent-os-boundary",
                        "dim": str(issue.get("field") or "agent_analysis"),
                        "issue": str(
                            issue.get("message") or "agent_analysis schema error"
                        ),
                        "evidence": str(
                            issue.get("failure_kind") or "agent_content_invalid"
                        ),
                        "suggested_fix": str(
                            issue.get("suggestion") or "稍后重试 Agent 分析"
                        ),
                    }
                )

    def _check_stages(self) -> None:
        roleplay = self.roleplay
        qualitative_execution = self.qualitative_execution
        if roleplay.get("required") and (
            roleplay.get("status") != "completed"
            or roleplay.get("agent_reviewed") is not True
        ):
            self._add_critical(
                "panel",
                "完整 Agent 评委角色扮演未完成",
                str(roleplay),
                "完成全部评委后重新合成",
                failure_records=execution_failure_records(roleplay, stage="roleplay"),
            )
        if qualitative_execution.get("required") and (
            qualitative_execution.get("status") != "completed"
            or qualitative_execution.get("agent_reviewed") is not True
        ):
            self._add_critical(
                "qualitative_deep_dive",
                "六维定性研究未满足 UZI 证据门",
                str(qualitative_execution),
                "完成三组分析；每维至少两条带冻结 URL 的不同 finding，可共用同一 URL；无 URL 的 unknown 单列披露，不凑足引用或虚构来源",
                failure_records=execution_failure_records(
                    qualitative_execution, stage="qualitative"
                ),
            )

    def combine(
        self,
        native_review: dict[str, object],
        agent_validation_issues: list[dict[str, object]],
        enabled_dimension_keys: set[str],
    ) -> dict[str, object]:
        pending_warnings = self._check_analysis(native_review)
        self._check_validation(agent_validation_issues)
        self._check_stages()
        # This statistic is informational. Only the unmodified native coverage
        # check above owns severity and the profile-specific denominator.
        coverage, _missing_critical = profile_integrity_coverage(
            self.raw,
            enabled_dimension_keys=enabled_dimension_keys,
        )

        deduped = _deduplicate_issues(
            cast(list[dict[str, object]], native_review["issues"]), self.issues
        )
        critical = sum(row.get("severity") == "critical" for row in deduped)
        warning = sum(row.get("severity") == "warning" for row in deduped)
        info = sum(row.get("severity") == "info" for row in deduped)
        skill_review = review_issue_summary(
            [row for row in self.issues if row.get("dim") != "pipeline"]
        )
        failure_records = _stage_failures(self.issues)
        execution_failed = bool(self.computation_error) or any(
            row.get("kind") != "source_gap" for row in failure_records
        )
        return {
            "ticker": self.symbol,
            "market": self.raw.get("market", "A"),
            "reviewed_at": datetime.now(UTC).isoformat(),
            "critical_count": critical,
            "warning_count": warning,
            "info_count": info,
            "passed": critical == 0,
            "report_allowed": critical == 0,
            "issues": deduped,
            "checks_run": native_review["checks_run"],
            "result_scope": "combined_delivery_gate",
            "native_python_review": native_review,
            "native_skill_completion": self._completion(skill_review, pending_warnings),
            "execution_status": {
                "status": "failed"
                if execution_failed
                else ("completed" if skill_review["passed"] else "incomplete"),
                "failure_records": failure_records,
                "computation_error": self.computation_error,
            },
            "frozen_input_safety": {
                "status": "not_evaluated_here",
                "checked_by": "frozen_manifest_gateway_and_materializer",
                "historical_pit": self.historical_pit,
            },
            "profile": self.profile,
            "school": self.school,
            "enabled_dimensions": list(profile_dimension_keys(self.profile)),
            "agent_dimensions": list(
                workflow_dimension_keys(
                    self.profile, full_agent_workflow=self.full_agent_workflow
                )
            ),
            "profile_coverage_pct": coverage,
            "gate_policy": (
                "uzi_full_agent_hard_gates;critical_blocks_html_pdf;warning_allowed"
                if self.full_agent_workflow
                else "uzi_native_lite_cli_warning_semantics;critical_blocks_html_pdf;warning_allowed"
            ),
        }

    def _completion(
        self, skill_review: dict[str, object], pending_warnings: list[dict[str, object]]
    ) -> dict[str, object]:
        return {
            **skill_review,
            "status": "completed" if skill_review["passed"] else "incomplete",
            "agent_analysis_required": self.agent_required,
            "roleplay": deepcopy(self.roleplay),
            "qualitative_execution": deepcopy(self.qualitative_execution),
            "warning_handling": {
                "required": self.full_agent_workflow,
                "pending_count": len(pending_warnings),
                "pending_issues": deepcopy(pending_warnings),
            },
        }
