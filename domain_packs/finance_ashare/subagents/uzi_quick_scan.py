"""Aggregate the ten quick-scan votes and present their evidence."""

from __future__ import annotations

from collections.abc import Iterable
from typing import NamedTuple, TypedDict, cast

from research_system.common.records import parse_values


class ScanVote(TypedDict):
    symbol: str
    investor_id: str
    perspective_id: str
    perspective_label: str
    investor_name_en: object
    methodology_source: object
    avatar_seed: object
    tier: object
    school: str
    required_dimensions: list[str]
    signal: str
    score: float
    confidence: float
    uzi_confidence: float
    reasoning: str
    headline: str
    pass_rules: list[dict[str, object]]
    fail_rules: list[dict[str, object]]
    pass_count: int
    fail_count: int
    skipped_rule_count: int
    weight_pass: int
    weight_total: int
    rule_engine_version: str
    skip_reason: str | None
    time_horizon: object
    position_sizing: object
    what_would_change_my_mind: object
    checks: list[dict[str, object]]
    is_methodology_perspective: bool
    is_real_person_advice: bool
    rule_mode: str


class ScanResult(NamedTuple):
    score: float | None
    verdict: str
    confidence: float


def summarize_votes(votes: list[ScanVote]) -> ScanResult:
    active_votes = [
        vote
        for vote in votes
        if vote["signal"] != "skip" and vote["pass_count"] + vote["fail_count"] > 0
    ]
    scores = [vote["score"] for vote in active_votes if vote["score"] >= 0]
    aggregate_score = round(sum(scores) / len(scores), 1) if scores else None
    if aggregate_score is None:
        verdict = "核心维度证据不足，暂不能形成速判结论"
    elif aggregate_score >= 65:
        verdict = "核心四维与方法论投票整体偏积极，但仍需核对风险与缺口"
    elif aggregate_score < 35:
        verdict = "核心四维与方法论投票整体偏谨慎，不宜忽略已识别风险"
    else:
        verdict = "核心四维与方法论投票分歧较大，当前以中性观察为宜"

    confidence = (
        round(sum(vote["confidence"] for vote in active_votes) / len(active_votes), 4)
        if active_votes
        else 0.0
    )
    return ScanResult(aggregate_score, verdict, confidence)


def parse_scan_risks(trap_data: dict[str, object], missing_dimensions: list[str]) -> list[str]:
    details = cast(Iterable[object], trap_data.get("signals_hit_detail") or [])
    risks: list[str] = []
    for detail in details:
        if isinstance(detail, dict):
            name = str(detail.get("name") or "").strip()
            evidence = "、".join(
                str(item) for item in parse_values(detail.get("evidence_kws")) if str(item).strip()
            )
            if name:
                risks.append(f"{name}{f'（{evidence}）' if evidence else ''}")
    if "18_trap" in missing_dimensions:
        risks.append("杀猪盘检测没有取得真实来源结果，安全等级未知")
    if missing_dimensions:
        risks.append(f"数据维度缺口：{', '.join(missing_dimensions)}")
    risks = list(dict.fromkeys(risks))[:2]
    if not risks:
        risks = ["未命中明确推广风险，但速判只覆盖四个核心维度"]

    return risks


def render_scan(
    symbol: str,
    result: ScanResult,
    votes: list[ScanVote],
    trap_level: str | None,
    risks: list[str],
) -> str:
    signal_labels = {
        "bullish": "看多",
        "bearish": "看空",
        "neutral": "中性",
        "skip": "跳过",
    }
    vote_lines = []
    for vote in votes:
        signal = vote["signal"]
        label = signal_labels.get(signal, signal)
        score = f" · {vote['score']:.1f} 分" if vote["score"] >= 0 else ""
        vote_lines.append(f"- {vote['perspective_label']}：{label}{score} · {vote['headline']}")
    return "\n".join(
        [
            f"# {symbol or '未知标的'} · UZI 速判",
            "",
            f"**一句话定调：** {result.verdict}。",
            "",
            f"**综合评分：** {f'{result.score:.1f}/100' if result.score is not None else '数据不足，未评分'}",
            "",
            "## 10 位方法论投票",
            "",
            *vote_lines,
            "",
            f"**杀猪盘安全等级：** {trap_level or '数据缺口，无法判断'}",
            "",
            "## 关键风险",
            "",
            *[f"- {risk}" for risk in risks],
            "",
            "> 仅为基于当前真实来源的研究辅助信息，不构成投资建议。",
        ]
    )
