"""Extract immutable UZI report conditions; never generate another research verdict."""

from __future__ import annotations

import math
import re
from collections.abc import Mapping
from copy import deepcopy
from dataclasses import dataclass
from datetime import date
from typing import NotRequired, TypedDict

from research_system.common.numbers import to_float, to_positive_float
from research_system.contracts.report_sources import HoldingReportSource
from research_system.strategies.contracts import (
    FactorEntryPolicy,
    StrategyDocumentV2,
)
from research_system.strategies.factors import extract_uzi_stock_factors
from research_system.strategies.models import DailyReportNode, DailyReportSet

POSITIVE_VERDICTS = frozenset({"值得重仓", "可以蹲一蹲", "可以蹲（偏弱）"})
NATIVE_VERDICTS = POSITIVE_VERDICTS | {
    "观望偏多",
    "观望中性",
    "观望偏空",
    "谨慎",
    "回避",
}
_PIT_ERRORS = {
    "point_in_time_unverified",
    "point_in_time_violation",
    "fund_symbol_mismatch",
    "report_symbol_mismatch",
}


def _parse_record(value: object) -> dict[str, object]:
    return value if isinstance(value, dict) else {}


def _parse_price(value: object) -> float | None:
    """Only upstream scalar CNY values are executable, not ranges or prose."""
    if isinstance(value, str):
        value = value.strip()
        if not re.fullmatch(r"[¥￥]?\s*\d+(?:\.\d+)?", value):
            return None
        value = value.lstrip("¥￥").strip()
    return to_positive_float(value)


def native_synthesis(source: HoldingReportSource, symbol: str) -> tuple[dict[str, object], str]:
    if source.synthesis:
        return source.synthesis, "synthesis"
    for index, result in enumerate(source.results):
        candidate = result.synthesis
        if candidate:
            ticker = candidate.get("ticker") or result.symbol
            if ticker is not None and str(ticker).partition(".")[0] == symbol.partition(".")[0]:
                return candidate, f"results[{index}].synthesis"
    if {"verdict_label", "dashboard"} <= source.model_fields_set:
        return source.public_payload(), "$"
    return {}, "synthesis"


def _compare_threshold(value: float, op: str, threshold: float) -> bool:
    if op == ">=":
        return value >= threshold
    if op == ">":
        return value > threshold
    if op == "<=":
        return value <= threshold
    if op == "<":
        return value < threshold
    return False


class _RuleResult(TypedDict):
    factor_id: str
    op: str
    threshold: float
    actual: float | None
    reason: NotRequired[str]


class _FactorEvaluation(TypedDict):
    mode: str
    passed: bool
    matched_rules: list[_RuleResult]
    failed_rules: list[_RuleResult]
    observed_factors: dict[str, float | None]
    active_panel_ratio: float | None


def _evaluate_factor_entry(source: dict[str, object], policy: FactorEntryPolicy) -> _FactorEvaluation:
    values: Mapping[str, float | None] = extract_uzi_stock_factors(source)["factor_values"]
    matched_rules: list[_RuleResult] = []
    failed_rules: list[_RuleResult] = []
    observed_factors: dict[str, float | None] = {}

    active_ratio = to_float(values.get("uzi_panel_active_ratio"))
    if policy.min_active_panel_ratio is not None:
        observed_factors["uzi_panel_active_ratio"] = active_ratio
        ratio_entry: _RuleResult = {
            "factor_id": "uzi_panel_active_ratio",
            "op": ">=",
            "threshold": policy.min_active_panel_ratio,
            "actual": active_ratio,
        }
        if active_ratio is not None and active_ratio >= policy.min_active_panel_ratio:
            matched_rules.append(ratio_entry)
        else:
            failed_rules.append(
                {
                    **ratio_entry,
                    "reason": "missing" if active_ratio is None else "below_min_active_ratio",
                }
            )

    for rule in policy.rules:
        actual = to_float(values.get(rule.factor_id))
        observed_factors[rule.factor_id] = actual
        entry: _RuleResult = {
            "factor_id": rule.factor_id,
            "op": rule.op,
            "threshold": rule.threshold,
            "actual": actual,
        }
        if actual is not None and _compare_threshold(actual, rule.op, rule.threshold):
            matched_rules.append(entry)
        else:
            failed_rules.append(
                {**entry, "reason": "missing" if actual is None else "threshold_not_met"}
            )

    return {
        "mode": policy.mode,
        "passed": len(matched_rules) > 0 and len(failed_rules) == 0,
        "matched_rules": matched_rules,
        "failed_rules": failed_rules,
        "observed_factors": observed_factors,
        "active_panel_ratio": active_ratio,
    }


def _parse_reference_price_errors(
    evidence: dict[str, object],
    *,
    symbol: str,
    as_of: date,
    prices: tuple[float, float, float] | None,
) -> list[str]:
    """Verify the actual 0_basic anchor used by the pinned native battle plan.

    Native score_fns reads 0_basic.data.price, not its qfq technical candles.
    The orchestration boundary verifies the fixed Bundle/snapshot; this layer
    checks that its evidence really supports these exact executable prices.
    """
    errors: list[str] = []
    anchor = _parse_price(evidence.get("price"))
    if evidence.get("status") != "verified" or anchor is None:
        errors.append("report_reference_price_unverified")
    if str(evidence.get("subject_code") or "").partition(".")[0] != symbol.partition(".")[0]:
        errors.append("report_reference_price_symbol_mismatch")
    if (
        evidence.get("basis"),
        evidence.get("currency"),
        evidence.get("price_unit"),
    ) != ("raw_unadjusted", "CNY", "per_share") or evidence.get("source_field") != "0_basic.data.price":
        errors.append("report_reference_price_basis_unverified")
    try:
        trade_day = date.fromisoformat(str(evidence.get("trade_date") or ""))
        report_day = date.fromisoformat(str(evidence.get("as_of_date") or ""))
        if report_day != as_of or trade_day > as_of:
            errors.append("report_reference_price_date_mismatch")
    except ValueError:
        errors.append("report_reference_price_date_unverified")
    if not all(evidence.get(key) for key in ("provider", "snapshot_id", "bundle_id")) or any(
        not re.fullmatch(r"[0-9a-fA-F]{64}", str(evidence.get(key) or ""))
        for key in ("snapshot_content_hash", "bundle_manifest_hash")
    ):
        errors.append("report_reference_price_lineage_missing")
    if (
        anchor is not None
        and prices is not None
        and any(
            not math.isclose(price, round(anchor * factor, 2), abs_tol=1e-9, rel_tol=0)
            for price, factor in zip(prices, (0.92, 0.85, 1.25), strict=True)
        )
    ):
        errors.append("battle_plan_reference_price_mismatch")
    return errors


@dataclass(frozen=True)
class _NativeReport:
    source: HoldingReportSource
    root: str
    battle_plan: dict[str, object]
    verdict_label: str
    verdict: str
    score: object
    artifact_id: str | None
    content_hash: str | None


def _parse_native_report(
    node: DailyReportNode, report_set: DailyReportSet
) -> tuple[_NativeReport, list[str]]:
    source = HoldingReportSource.from_db(node.source_json)
    synthesis, root = native_synthesis(source, node.subject_code)
    battle_plan = _parse_record(_parse_record(synthesis.get("dashboard")).get("battle_plan"))
    verdict_label = str(synthesis.get("verdict_label") or "")
    # Upstream adds a school-disagreement suffix; score rounding is not authoritative.
    verdict = verdict_label.split("·", 1)[0].strip()
    errors: list[str] = []
    if node.status not in {"completed", "available", "final"}:
        errors.append("holding_report_unavailable")
    if source.report_allowed is not True:
        errors.append("report_not_allowed")
    critical_count = to_float(source.critical_count)
    if critical_count is not None and critical_count > 0:
        errors.append("critical_issues_present")
    gaps = {
        str(gap) for group in (node.data_gaps_json, report_set.data_gaps_json) if group for gap in group
    }
    errors.extend(sorted(gaps & _PIT_ERRORS))
    ticker = str(synthesis.get("ticker") or "")
    if ticker and ticker.partition(".")[0] != node.subject_code.partition(".")[0]:
        errors.append("report_symbol_mismatch")
    if not re.fullmatch(r"\d{6}(?:\.(?:SH|SZ|BJ))?", node.subject_code):
        errors.append("report_condition_market_unsupported")
    # A holding context link is not the native analysis artifact.  Production
    # nodes retain its ID separately while content_hash refers to the native
    # content; never pair the context ID with that unrelated hash.
    canonical_hash = source.canonical_content_hash
    has_canonical = source.has_canonical_reference
    artifact_id = source.canonical_artifact_id if has_canonical else node.artifact_id
    content_hash = canonical_hash if has_canonical else node.content_hash
    if not artifact_id or not content_hash:
        errors.append("report_artifact_lineage_missing")
    if has_canonical and canonical_hash and canonical_hash != node.content_hash:
        errors.append("report_artifact_lineage_mismatch")
    if verdict not in NATIVE_VERDICTS:
        errors.append("native_verdict_missing_or_unknown")
    return _NativeReport(
        source,
        root,
        battle_plan,
        verdict_label,
        verdict,
        synthesis.get("overall_score"),
        artifact_id,
        content_hash,
    ), errors


def _parse_price_fields(
    report: _NativeReport,
    symbol: str,
    as_of: date,
) -> tuple[dict[str, object], list[str]]:
    errors: list[str] = []
    entry = _parse_price(report.battle_plan.get("entry"))
    stop = _parse_price(report.battle_plan.get("stop"))
    target = _parse_price(report.battle_plan.get("target"))
    if entry is None or stop is None or target is None:
        errors.append("battle_plan_prices_not_executable")
        prices = None
    else:
        prices = (entry, stop, target)
        if not stop < entry < target:
            errors.append("battle_plan_price_order_invalid")
    evidence = report.source.reference_price_evidence
    reference_price_evidence = deepcopy(evidence) if evidence is not None else {}
    price_errors = _parse_reference_price_errors(
        reference_price_evidence, symbol=symbol, as_of=as_of, prices=prices
    )
    errors.extend(price_errors)
    return {
        "prices": {"entry": entry, "stop": stop, "target": target},
        "currency": "CNY" if not price_errors else None,
        "price_unit": "per_share" if not price_errors else None,
        "adjustment": "raw" if not price_errors else None,
        "price_basis_verified": not price_errors,
        "reference_price_evidence": reference_price_evidence,
        "suggested_collection": {
            "symbols": [symbol],
            "market": "CN_EQUITY",
            "dimensions": ["0_basic"],
            "start_date": as_of.isoformat(),
            "end_date": as_of.isoformat(),
            "mode": "force_all",
        }
        if price_errors and reference_price_evidence.get("status") != "not_evaluated"
        else None,
    }, errors


@dataclass(frozen=True)
class _EntryDecision:
    permitted: bool
    price_mode: str
    reason: str
    evaluation: _FactorEvaluation | None


def _entry_decision(report: _NativeReport, policy: FactorEntryPolicy | None) -> _EntryDecision:
    native_ok = report.verdict in POSITIVE_VERDICTS
    if policy is None or policy.mode == "native_verdict":
        reason = "native_positive_verdict" if native_ok else "native_verdict_no_new_entry"
        return _EntryDecision(native_ok, "battle_plan_entry", reason, None)
    evaluation = _evaluate_factor_entry(report.source.public_payload(), policy)
    if evaluation["passed"]:
        return _EntryDecision(True, policy.entry_price_mode, "factor_entry_rules_met", evaluation)
    if policy.mode == "native_or_factor" and native_ok:
        return _EntryDecision(True, policy.entry_price_mode, "native_positive_verdict", evaluation)
    return _EntryDecision(False, policy.entry_price_mode, "factor_entry_rules_not_met", evaluation)


class SignalValues(TypedDict):
    state: str
    score_lower_bound: float
    score_upper_bound: float
    confidence: float
    coverage: float
    reasons: list[str]
    execution_plan: NotRequired[dict[str, object]]


class HoldingSignalValues(SignalValues):
    subject_code: str


def report_condition_calculation(
    node: DailyReportNode, report_set: DailyReportSet, document: StrategyDocumentV2
) -> HoldingSignalValues:
    report, errors = _parse_native_report(node, report_set)
    price_fields, price_errors = _parse_price_fields(report, node.subject_code, report_set.as_of_date)
    errors.extend(price_errors)
    weight = to_float(node.disclosed_weight_pct)
    if weight is None or not 0 <= weight <= 100:
        errors.append("original_disclosed_weight_unavailable")
    decision = _entry_decision(report, document.report_signal.factor_entry)
    plan: dict[str, object] = {
        "schema_version": "1",
        "model": document.report_signal.model,
        "extractor_version": document.report_signal.extractor_version,
        "uzi_source_commit": document.pins.uzi_source_commit,
        "subject_code": node.subject_code,
        "source_report_set_id": report_set.id,
        "source_report_revision": report_set.revision,
        "source_node_id": node.id,
        "source_artifact_id": report.artifact_id,
        "source_content_hash": report.content_hash,
        "context_link_artifact_id": report.source.context_link_artifact_id,
        "source_field": f"{report.root}.dashboard.battle_plan",
        "report_as_of": report_set.as_of_date.isoformat(),
        "native_verdict": report.verdict,
        "native_verdict_label": report.verdict_label,
        "native_overall_score": report.score,
        "native_battle_plan": deepcopy(report.battle_plan),
        **price_fields,
        "original_disclosed_weight_pct": weight,
        "entry_fraction": document.report_signal.entry_fraction,
        "max_single_stock_pct": document.execution.max_single_stock_pct,
        "entry_price_mode": decision.price_mode,
        "entry_permitted": not errors and decision.permitted,
        "executable": not errors,
        "errors": errors,
        "execution_rules": document.report_signal.model_dump(mode="json"),
        **({"factor_evaluation": decision.evaluation} if decision.evaluation is not None else {}),
    }
    score = to_float(report.score)
    state = "BLOCKED" if errors else "ALLOW_BUY" if plan["entry_permitted"] else "WATCH"
    return {
        "subject_code": node.subject_code,
        "state": state,
        "score_lower_bound": score if score is not None else 0.0,
        "score_upper_bound": score if score is not None else 0.0,
        "confidence": float(node.confidence or 0.0),
        "coverage": 0.0 if errors else 1.0,
        "reasons": errors or [decision.reason],
        "execution_plan": plan,
    }
