"""Read persisted child artifacts for holding report delivery and recovery."""

from __future__ import annotations

import re
from collections.abc import Iterable, Iterator, Mapping
from typing import Any, NamedTuple, cast

from research_system.runtime import finance


class _Artifact(NamedTuple):
    kind: object
    status: str
    row: Mapping[str, Any]
    content: dict[str, object] | None


def _parse_active_artifacts(detail: Mapping[str, Any]) -> list[_Artifact]:
    rows = detail.get("artifacts")
    active: list[_Artifact] = []
    if not rows:
        return active
    for row in rows:
        if isinstance(row, dict):
            status = str(row.get("status") or "active")
            if status == "active":
                content = row.get("content")
                active.append(
                    _Artifact(
                        row.get("artifact_type"),
                        status,
                        row,
                        content if isinstance(content, dict) else None,
                    )
                )
    return active


def _latest(active: list[_Artifact], kind: str) -> _Artifact | None:
    return next((row for row in reversed(active) if row.kind == kind), None)


def _parse_issues(content: Mapping[str, Any] | None) -> Iterator[dict[str, object]]:
    results = content.get("results") if content else None
    if not results:
        return
    for result in results:
        if isinstance(result, dict):
            review = result.get("self_review")
            issues = review.get("issues") if review else None
            if issues:
                yield from (issue for issue in issues if isinstance(issue, dict))


def _parse_gaps(values: Iterable[object] | None) -> Iterator[str]:
    if values:
        yield from (str(value) for value in values if str(value).strip())


def _parse_report_gaps(artifact: _Artifact) -> Iterator[str]:
    yield from _parse_gaps(artifact.row.get("risk_flags"))
    if artifact.content is not None:
        yield from _parse_gaps(
            cast(Iterable[object] | None, artifact.content.get("data_gap"))
        )
    if artifact.kind == "uzi_native_analysis":
        for issue in _parse_issues(artifact.content):
            if issue.get("severity") in {"critical", "warning"}:
                yield str(
                    issue.get("issue") or issue.get("dim") or "uzi_self_review_issue"
                )


def _parse_allowed(artifact: _Artifact | None) -> bool:
    if (
        artifact is None
        or artifact.content is None
        or artifact.content.get("report_allowed") is not True
    ):
        return False
    # Historical artifacts omit the count when no critical issue was recorded.
    count = cast(int | float | str | None, artifact.content.get("critical_count"))
    return int(count or 0) == 0


def _parse_link(artifact: _Artifact, report: _Artifact) -> bool:
    # Legacy delivery compares the encoded identifiers even if both are absent.
    reference = (
        report.content.get("native_analysis_artifact_id") if report.content else None
    )
    return str(reference or "") == str(artifact.row.get("artifact_id") or "")


def report_state(detail: Mapping[str, Any]) -> tuple[bool, list[str]]:
    active = _parse_active_artifacts(detail)
    native = _latest(active, "uzi_native_analysis")
    report = _latest(active, "research_report")
    gaps = [
        gap
        for artifact in active
        if artifact.kind in {"uzi_native_analysis", "research_report"}
        for gap in _parse_report_gaps(artifact)
    ]
    allowed = _parse_allowed(native)
    if native is None:
        gaps.append("uzi_native_analysis_missing")
    elif not allowed:
        gaps.append("uzi_critical_quality_gate_blocked")
    if report is None:
        gaps.append("uzi_native_research_report_missing")
    available = (
        native is not None
        and report is not None
        and allowed
        and _parse_allowed(report)
        and _parse_link(native, report)
    )
    return available, list(dict.fromkeys(gaps))


def _public_gate_text(value: object, fallback: str) -> str:
    text = " ".join(str(value or "").split()).strip() or fallback
    # Stack trace filtering in the UI must not hide a business reason.
    return re.sub(r"\b[A-Z][A-Za-z0-9_]*(?:Error|Exception)\b", "运行异常", text)


def _secondary_issue(dimension: str, failure: str, message: object) -> bool:
    if dimension == "qualitative_deep_dive":
        return "not_requested" in failure
    return dimension == "agent_analysis" and (
        failure in {"file not found", "agent_reviewed!=true"}
        or "agent_analysis.json 不存在" in str(message)
        or "Agent 分析缺失或未确认" in str(message)
    )


def _suggested_fix(dimension: str, failure: str, suggested: object) -> str:
    if failure == "llm_transport_timeout":
        return (
            "模型服务响应超时；请稍后仅重试此项，系统会按当前研究档位重新生成结构化分析"
        )
    if failure == "llm_provider_unavailable":
        return "模型上游服务暂时不可用；系统已完成短退避重试，可稍后仅重试此项"
    text = _public_gate_text(suggested, "")
    if dimension == "agent_analysis" and "可以忽略" in text:
        return "在 Agent OS 中完成结构化 Agent 分析后重算与自审，不允许忽略该 critical"
    if "run.py" in text or "fetch_X" in text:
        return "先在数据中心补齐缺失维度并冻结新 Bundle，再生成报告修订；冻结报告不联网补采"
    if "stage2" in text:
        return "通过 Agent OS 重新合成并执行 UZI 质量自审"
    return text


class _Critical(NamedTuple):
    dimension: str
    failure: str
    message: object
    suggested: object


def _parse_critical(detail: Mapping[str, Any]) -> list[_Critical]:
    native = _latest(_parse_active_artifacts(detail), "uzi_native_analysis")
    if native is None:
        return []
    return [
        _Critical(
            str(issue.get("dim") or ""),
            str(issue.get("evidence") or ""),
            issue.get("issue"),
            issue.get("suggested_fix"),
        )
        for issue in _parse_issues(native.content)
        if str(issue.get("severity") or "").lower() == "critical"
    ]


def terminal_report_error(detail: Mapping[str, Any], final_status: str) -> str:
    critical = _parse_critical(detail)
    outage = any(
        issue.dimension == "agent_analysis"
        and issue.failure in {"llm_transport_timeout", "llm_provider_unavailable"}
        for issue in critical
    )
    rows: dict[tuple[str, str], None] = {}
    failures: set[str] = set()
    agent_only = True
    for dimension, failure, message, suggested in critical:
        if outage and _secondary_issue(dimension, failure, message):
            continue
        issue_text = _public_gate_text(message, "未说明的质量缺口")
        fix = _suggested_fix(dimension, failure, suggested)
        rows[issue_text, fix] = None
        agent_only = agent_only and dimension == "agent_analysis"
        failures.add(failure)
    if rows:
        details = "；".join(
            f"{issue}（建议：{fix}）" if fix else issue for issue, fix in rows
        )
        if agent_only and "llm_transport_timeout" in failures:
            return f"UZI 质量门未通过：{details}。模型请求已超时，可稍后仅重试此项。"
        if agent_only and "llm_provider_unavailable" in failures:
            return (
                f"UZI 质量门未通过：{details}。模型上游暂时不可用，可稍后仅重试此项。"
            )
        return f"UZI 质量门未通过：{details}。输入缺口需先在数据中心补齐并冻结新 Bundle；模型或内容错误可仅重试此项。"
    if final_status == "gated":
        return "UZI 质量门未通过，但子运行未返回具体 critical；请打开“证据”查看运行事件后仅重试此项。"
    return f"子运行以 {final_status} 状态结束，未生成完整报告"


def detail_status(detail: Mapping[str, Any]) -> str:
    turn = detail.get("turn")
    status = turn.get("status") if turn else None
    if status:
        return str(status)
    snapshot = detail.get("snapshot")
    return str(snapshot.get("status") or "") if snapshot else ""


def failure_reason_code(detail: Mapping[str, Any], recovery: Mapping[str, Any]) -> str:
    kind = cast(str, recovery["kind"])
    if kind == "deadline_exceeded" or detail_status(detail) == "timed_out":
        return "timeout"
    for record in recovery.get("failure_records", ()):
        if record.get("kind"):
            return cast(str, record["kind"])
    if kind == "complete":
        return "holding_stock_report_incomplete"
    return kind if kind != "unknown" else "holding_stock_report_failed"


def _parse_recovery_content(detail: Mapping[str, Any]) -> dict[str, object]:
    # Unlike the display path, recovery accepts an omitted status but not explicit null.
    artifacts = detail.get("artifacts")
    if artifacts:
        for row in reversed(list(artifacts)):
            if (
                isinstance(row, dict)
                and row.get("artifact_type") == "uzi_native_analysis"
                and row.get("status", "active") == "active"
            ):
                content = row.get("content")
                return content if isinstance(content, dict) else {}
    return {}


def recovery_decision(detail: Mapping[str, Any]) -> dict[str, object]:
    native_recovery = finance.report_recovery.native_recovery
    return native_recovery(
        _parse_recovery_content(detail), run_status=detail_status(detail)
    )


def recovery_fingerprint(detail: Mapping[str, Any]) -> tuple[object, ...]:
    """Compare durable evidence and issues without clocks or attempt counters."""
    active = _parse_active_artifacts(detail)
    native = _latest(active, "uzi_native_analysis")
    issues = list(_parse_issues(native.content)) if native is not None else []
    recovery = finance.report_recovery
    signature = sorted(
        (
            str(artifact.kind or ""),
            recovery.recovery_content_hash(artifact.content)
            if artifact.content is not None
            else str(artifact.row.get("content_hash") or ""),
            artifact.status,
        )
        for artifact in active
    )
    return (
        detail_status(detail),
        tuple(signature),
        recovery.recovery_issue_signature(issues),
    )
