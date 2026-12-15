from __future__ import annotations

from dataclasses import dataclass
from datetime import date
from typing import Any, Iterable

from research_system.common.numbers import parse_non_boolean_float
from research_system.contracts.report_sources import HoldingReportSource
from research_system.strategies.contracts import (
    REGISTERED_HOLDING_FACTORS,
    UZI_DIMENSION_FACTOR_SPECS,
    UZI_SCHOOL_FACTOR_SPECS,
    StrategyDocumentV1,
)


@dataclass(frozen=True)
class ScoreBounds:
    lower: float
    upper: float
    coverage: float
    confidence: float
    values: dict[str, float | None]
    missing: tuple[str, ...]

    def payload(self) -> dict[str, Any]:
        return {
            "score_lower_bound": round(self.lower, 6),
            "score_upper_bound": round(self.upper, 6),
            "coverage": round(self.coverage, 6),
            "confidence": round(self.confidence, 6),
            "values": self.values,
            "missing": list(self.missing),
        }


@dataclass(frozen=True)
class CompositeScore:
    lower: float
    upper: float
    coverage: float
    confidence: float
    modules: dict[str, ScoreBounds]

    def payload(self) -> dict[str, Any]:
        return {
            "score_lower_bound": round(self.lower, 6),
            "score_upper_bound": round(self.upper, 6),
            "coverage": round(self.coverage, 6),
            "confidence": round(self.confidence, 6),
            "modules": {key: value.payload() for key, value in self.modules.items()},
        }


_BREAKPOINTS: dict[str, tuple[tuple[float, float], ...]] = {
    "year_1_return": ((-30, 0), (-10, 20), (0, 45), (10, 60), (25, 80), (45, 100)),
    "since_inception_annualized": ((-20, 0), (0, 40), (5, 55), (12, 75), (20, 90), (30, 100)),
    "benchmark_excess_year_1": ((-25, 0), (-10, 20), (0, 50), (5, 70), (15, 90), (25, 100)),
    "max_drawdown": ((0, 100), (8, 90), (15, 75), (25, 55), (40, 25), (60, 0)),
    "volatility": ((0, 100), (10, 90), (18, 75), (28, 50), (40, 25), (60, 0)),
    "fee": ((0, 100), (0.25, 90), (0.75, 70), (1.5, 40), (3.0, 0)),
    "return_consistency": ((0, 0), (25, 25), (50, 50), (70, 75), (85, 90), (100, 100)),
}


def score_registered_factor(name: str, raw_value: Any) -> float | None:
    value = parse_non_boolean_float(raw_value)
    if value is None:
        return None
    if name in {"max_drawdown", "volatility", "fee"}:
        value = abs(value)
    if name == "return_consistency" and 0 <= value <= 1:
        value *= 100
    points = _BREAKPOINTS.get(name)
    if points is None:
        if name in REGISTERED_HOLDING_FACTORS or name in {
            "count_coverage",
            "weight_coverage",
            "disclosure_freshness",
            "concentration_risk",
            "lookthrough_completeness",
            "unsupported_weight",
        }:
            if name in {"count_coverage", "weight_coverage", "lookthrough_completeness"} and 0 <= value <= 1:
                value *= 100
            return _clamp(value)
        return None
    return round(_interpolate(value, points), 6)


def weighted_bounds(
    values: dict[str, float | None],
    weights: dict[str, float],
    *,
    confidence: float = 1.0,
) -> ScoreBounds:
    lower = 0.0
    observed_weight = 0.0
    missing: list[str] = []
    normalized_values: dict[str, float | None] = {}
    for name, weight in weights.items():
        value = values.get(name)
        normalized_values[name] = None if value is None else _clamp(value)
        if value is None:
            missing.append(name)
            continue
        lower += _clamp(value) * weight
        observed_weight += weight
    upper = lower + max(0.0, 1.0 - observed_weight) * 100.0
    return ScoreBounds(
        lower=_clamp(lower),
        upper=_clamp(upper),
        coverage=_unit(observed_weight),
        confidence=_unit(min(confidence, observed_weight if observed_weight else 0.0)),
        values=normalized_values,
        missing=tuple(missing),
    )


def extract_fund_factor_values(payload: dict[str, Any]) -> dict[str, float | None]:
    direct = _record(payload.get("factor_values"))
    returns = _record(payload.get("returns_pct"))
    risk = _record(payload.get("risk"))
    benchmark = _record(payload.get("benchmark"))
    comparison = _record(payload.get("comparison"))
    values = {
        "year_1_return": _first_number(
            direct.get("year_1_return"),
            returns.get("year_1"),
            payload.get("year_1_return_pct"),
        ),
        "since_inception_annualized": _first_number(
            direct.get("since_inception_annualized"),
            risk.get("since_inception_annualized_return_pct"),
            risk.get("annualized_return_pct"),
            payload.get("annualized_return_pct"),
        ),
        "benchmark_excess_year_1": _first_number(
            direct.get("benchmark_excess_year_1"),
            benchmark.get("excess_return_year_1_pct"),
            comparison.get("benchmark_excess_year_1_pct"),
            payload.get("benchmark_excess_year_1_pct"),
        ),
        "max_drawdown": _first_number(
            direct.get("max_drawdown"),
            risk.get("max_drawdown_pct"),
            payload.get("max_drawdown_pct"),
        ),
        "volatility": _first_number(
            direct.get("volatility"),
            risk.get("annualized_volatility_pct"),
            risk.get("volatility_pct"),
            payload.get("volatility_pct"),
        ),
        "fee": _first_number(
            direct.get("fee"),
            payload.get("fee_pct"),
            _record(payload.get("fees")).get("management_fee_pct"),
        ),
        "return_consistency": _first_number(
            direct.get("return_consistency"),
            risk.get("positive_period_ratio"),
            risk.get("return_consistency_pct"),
            payload.get("return_consistency_pct"),
        ),
    }
    return {name: score_registered_factor(name, value) for name, value in values.items()}


def fund_performance_score(payload: dict[str, Any], document: StrategyDocumentV1) -> ScoreBounds:
    return weighted_bounds(
        extract_fund_factor_values(payload),
        document.factor_weights.fund_performance_risk,
        confidence=_unit(_first_number(payload.get("confidence"), 1.0) or 0.0),
    )


def holding_stock_quality_score(
    holdings: Iterable[dict[str, Any]],
    *,
    expected_count: int,
    factor_weights: dict[str, float] | None = None,
) -> ScoreBounds:
    rows = [dict(row) for row in holdings]
    weights_map = dict(factor_weights or {"uzi_overall_score": 1.0})
    if expected_count <= 0:
        return ScoreBounds(
            0,
            100,
            0,
            0,
            {key: None for key in weights_map},
            tuple(weights_map.keys()),
        )

    raw_weights = [_first_number(row.get("effective_weight_pct"), row.get("fund_weight_pct")) for row in rows]
    reliable_weights = all(value is not None and value >= 0 for value in raw_weights) and sum(
        value or 0.0 for value in raw_weights
    ) > 0
    if reliable_weights:
        expected_weight = sum(value or 0.0 for value in raw_weights)
        # Missing top-N slots retain their score mass.  Re-normalising only the
        # disclosed rows to 100% would silently amplify incomplete evidence.
        disclosed_count_mass = min(1.0, len(rows) / expected_count)
        normalized_weights = [
            ((value or 0.0) / expected_weight) * disclosed_count_mass
            for value in raw_weights
        ]
    else:
        normalized_weights = [1.0 / expected_count for _ in rows]

    is_legacy_single = set(weights_map) == {"uzi_overall_score"}
    lower = 0.0
    observed_weight = 0.0
    observed_count = 0
    confidences: list[float] = []
    factor_weighted_sums: dict[str, float] = {key: 0.0 for key in weights_map}
    factor_observed_weights: dict[str, float] = {key: 0.0 for key in weights_map}

    for row, weight in zip(rows, normalized_weights):
        if str(row.get("status") or "") not in {"completed", "available", "final"}:
            continue
        if is_legacy_single:
            score = extract_uzi_score(row)
            if score is None:
                continue
            lower += score * weight
            factor_weighted_sums["uzi_overall_score"] += score * weight
            factor_observed_weights["uzi_overall_score"] += weight
        else:
            extracted = extract_uzi_stock_factors(row)["factor_values"]
            row_score = 0.0
            row_obs_w = 0.0
            for fkey, fweight in weights_map.items():
                fval = parse_non_boolean_float(extracted.get(fkey))
                if fval is None:
                    continue
                clamped = _clamp(fval)
                row_score += clamped * float(fweight)
                row_obs_w += float(fweight)
                factor_weighted_sums[fkey] += clamped * weight
                factor_observed_weights[fkey] += weight
            if row_obs_w <= 0:
                continue
            lower += row_score * weight
        observed_weight += weight
        observed_count += 1
        confidences.append(_unit(_first_number(row.get("confidence"), 1.0) or 0.0))

    count_coverage = min(1.0, observed_count / expected_count)
    weight_coverage = min(1.0, observed_weight)
    coverage = min(count_coverage, weight_coverage) if reliable_weights else count_coverage
    missing_weight = max(0.0, 1.0 - observed_weight)
    confidence = min(confidences, default=0.0)
    confidence = min(confidence, coverage)
    values_out: dict[str, float | None] = {}
    missing_out: list[str] = []
    for fkey in weights_map:
        if factor_observed_weights[fkey] > 0:
            values_out[fkey] = round(factor_weighted_sums[fkey], 6)
        else:
            values_out[fkey] = None
        if observed_count != expected_count or factor_observed_weights[fkey] <= 0:
            missing_out.append(fkey)
    return ScoreBounds(
        lower=_clamp(lower),
        upper=_clamp(lower + missing_weight * 100.0),
        coverage=_unit(coverage),
        confidence=_unit(confidence),
        values=values_out,
        missing=tuple(dict.fromkeys(missing_out)),
    )


def holding_structure_score(
    *,
    holdings: Iterable[dict[str, Any]],
    expected_count: int,
    disclosure_age_days: int | None,
    is_lookthrough: bool,
    document: StrategyDocumentV1,
) -> ScoreBounds:
    rows = [dict(row) for row in holdings]
    completed = [row for row in rows if str(row.get("status") or "") in {"completed", "available", "final"}]
    count_coverage = len(completed) / expected_count if expected_count else 0.0
    all_weights = [_first_number(row.get("effective_weight_pct"), row.get("fund_weight_pct")) for row in rows]
    weight_available = all(value is not None and value >= 0 for value in all_weights) and sum(
        value or 0.0 for value in all_weights
    ) > 0
    if weight_available:
        total_weight = sum(value or 0.0 for value in all_weights)
        completed_weight = sum(
            (weight or 0.0)
            for row, weight in zip(rows, all_weights)
            if row in completed
        )
        weight_coverage = completed_weight / total_weight
        unsupported_weight = sum(
            (weight or 0.0)
            for row, weight in zip(rows, all_weights)
            if not bool(row.get("supported", True))
        ) / total_weight
    else:
        weight_coverage = None
        unsupported_weight = None
    concentration = max((value or 0.0 for value in all_weights), default=0.0) if weight_available else None
    values = {
        "count_coverage": score_registered_factor("count_coverage", count_coverage),
        "weight_coverage": score_registered_factor("weight_coverage", weight_coverage),
        "disclosure_freshness": _freshness_score(disclosure_age_days, document.quality_gates.max_holding_staleness_days),
        "concentration_risk": None if concentration is None else _clamp(100.0 - max(0.0, concentration - 10.0) * 3.0),
        "lookthrough_completeness": 100.0 if not is_lookthrough else score_registered_factor("lookthrough_completeness", weight_coverage),
        "unsupported_weight": None if unsupported_weight is None else _clamp(100.0 - unsupported_weight * 100.0),
    }
    return weighted_bounds(
        values,
        document.factor_weights.holding_structure_quality,
        confidence=min(count_coverage, weight_coverage if weight_coverage is not None else count_coverage),
    )


def composite_fund_score(
    *,
    fund_payload: dict[str, Any],
    holdings: Iterable[dict[str, Any]],
    expected_count: int,
    disclosure_age_days: int | None,
    is_lookthrough: bool,
    document: StrategyDocumentV1,
) -> CompositeScore:
    modules = {
        "fund_performance_risk": fund_performance_score(fund_payload, document),
        "holding_stock_quality": holding_stock_quality_score(
            holdings,
            expected_count=expected_count,
            factor_weights=document.factor_weights.holding_stock_quality,
        ),
        "holding_structure_quality": holding_structure_score(
            holdings=holdings,
            expected_count=expected_count,
            disclosure_age_days=disclosure_age_days,
            is_lookthrough=is_lookthrough,
            document=document,
        ),
    }
    weights = document.fund_composite.model_dump(mode="python")
    lower = sum(modules[name].lower * float(weights[name]) for name in modules)
    upper = sum(modules[name].upper * float(weights[name]) for name in modules)
    coverage = sum(modules[name].coverage * float(weights[name]) for name in modules)
    confidence = min((module.confidence for module in modules.values()), default=0.0)
    confidence = min(confidence, coverage)
    return CompositeScore(
        lower=_clamp(lower),
        upper=_clamp(upper),
        coverage=_unit(coverage),
        confidence=_unit(confidence),
        modules=modules,
    )


def parse_factor_source(payload: dict[str, object]) -> HoldingReportSource | None:
    match payload.get("source"):
        case HoldingReportSource() as parsed:
            return parsed
        case dict() as source if source:
            return HoldingReportSource.from_db(source)
        case _:
            stored = payload.get("source_json")
            return HoldingReportSource.from_db(stored) if stored is not None else None


def extract_uzi_score(payload: dict[str, Any]) -> float | None:
    direct = _first_number(
        payload.get("uzi_overall_score"),
        payload.get("overall_score"),
        _record(payload.get("synthesis")).get("overall_score"),
    )
    if direct is not None:
        return _clamp(direct)
    source = parse_factor_source(payload)
    if source is None:
        return None
    direct = _first_number(
        source.uzi_overall_score,
        source.overall_score,
        source.synthesis.get("overall_score") if source.synthesis is not None else None,
    )
    if direct is not None:
        return _clamp(direct)
    for result in source.results:
        if result.synthesis is not None:
            score = _first_number(result.synthesis.get("overall_score"))
            if score is not None:
                return _clamp(score)
    return None


def point_in_time_available(
    *,
    as_of_date: date,
    published_at: str | None,
    first_seen_at: str | None,
) -> bool:
    for value in (published_at, first_seen_at):
        if not value:
            continue
        try:
            observed = date.fromisoformat(str(value)[:10])
        except ValueError:
            continue
        return observed <= as_of_date
    return False


def _freshness_score(age_days: int | None, maximum: int) -> float | None:
    if age_days is None:
        return None
    if age_days <= 30:
        return 100.0
    if age_days >= maximum:
        return 0.0
    return _clamp(100.0 * (maximum - age_days) / max(1, maximum - 30))


def _interpolate(value: float, points: tuple[tuple[float, float], ...]) -> float:
    if value <= points[0][0]:
        return points[0][1]
    if value >= points[-1][0]:
        return points[-1][1]
    for (left_x, left_y), (right_x, right_y) in zip(points, points[1:]):
        if left_x <= value <= right_x:
            ratio = (value - left_x) / (right_x - left_x)
            return left_y + ratio * (right_y - left_y)
    return 0.0


def _record(value: Any) -> dict[str, Any]:
    return dict(value) if isinstance(value, dict) else {}


def _first_number(*values: Any) -> float | None:
    for value in values:
        converted = parse_non_boolean_float(value)
        if converted is not None:
            return converted
    return None


def _clamp(value: float) -> float:
    return min(100.0, max(0.0, float(value)))


def _unit(value: float) -> float:
    return min(1.0, max(0.0, float(value)))


def extract_uzi_stock_factors(payload: dict[str, Any]) -> dict[str, Any]:
    """Extract formal 0-100 quantitative factors from a stock's UZI analysis output."""

    root = _unwrap_uzi_stock_result(payload)
    synthesis = _record(root.get("synthesis"))
    panel = _record(root.get("panel"))
    dims_outer = _record(root.get("dimensions"))
    dims_inner = _record(dims_outer.get("dimensions")) or dims_outer

    factor_values: dict[str, float | None] = {}
    dimensions_detail: list[dict[str, Any]] = []
    for factor_key, dim_key, label_cn in UZI_DIMENSION_FACTOR_SPECS:
        entry = _record(dims_inner.get(dim_key))
        raw_score = parse_non_boolean_float(entry.get("score"))
        norm_score = _clamp(round(raw_score * 10.0, 2)) if raw_score is not None else None
        factor_values[factor_key] = norm_score
        dimensions_detail.append(
            {
                "factor_key": factor_key,
                "dimension_key": dim_key,
                "label": label_cn,
                "raw_score": raw_score,
                "score": norm_score,
                "weight": parse_non_boolean_float(entry.get("weight")),
                "summary": str(entry.get("label") or ""),
            }
        )

    overall_score = extract_uzi_score(root)
    fundamental_score = _first_number(
        synthesis.get("fundamental_score"),
        dims_outer.get("fundamental_score"),
    )
    panel_consensus = _first_number(
        synthesis.get("panel_consensus"),
        panel.get("panel_consensus"),
    )
    factor_values["uzi_overall_score"] = round(_clamp(overall_score), 2) if overall_score is not None else None
    factor_values["uzi_fundamental_score"] = round(_clamp(fundamental_score), 2) if fundamental_score is not None else None
    factor_values["uzi_panel_consensus"] = round(_clamp(panel_consensus), 2) if panel_consensus is not None else None

    signal_dist = _record(panel.get("signal_distribution"))
    bullish = int(parse_non_boolean_float(signal_dist.get("bullish")) or 0)
    neutral = int(parse_non_boolean_float(signal_dist.get("neutral")) or 0)
    bearish = int(parse_non_boolean_float(signal_dist.get("bearish")) or 0)
    skip = int(parse_non_boolean_float(signal_dist.get("skip")) or 0)
    active = bullish + neutral + bearish
    total_votes = active + skip
    if active == 0:
        # Fallback to school_scores counts if signal_distribution is missing.
        school_src = _record(synthesis.get("school_scores")) or _record(panel.get("school_scores"))
        for sc in school_src.values():
            if not isinstance(sc, dict):
                continue
            bullish += int(parse_non_boolean_float(sc.get("bullish")) or 0)
            neutral += int(parse_non_boolean_float(sc.get("neutral")) or 0)
            bearish += int(parse_non_boolean_float(sc.get("bearish")) or 0)
            skip += int(parse_non_boolean_float(sc.get("skip")) or 0)
        active = bullish + neutral + bearish
        total_votes = active + skip

    factor_values["uzi_panel_bullish_ratio"] = round(bullish / active * 100.0, 2) if active > 0 else None
    factor_values["uzi_panel_bearish_ratio"] = round(bearish / active * 100.0, 2) if active > 0 else None
    factor_values["uzi_panel_net_sentiment"] = (
        round(_clamp(50.0 + ((bullish - bearish) / active) * 50.0), 2) if active > 0 else None
    )
    factor_values["uzi_panel_active_ratio"] = round(active / total_votes * 100.0, 2) if total_votes > 0 else None

    school_scores = _record(synthesis.get("school_scores")) or _record(panel.get("school_scores"))
    schools_detail: list[dict[str, Any]] = []
    for factor_key, sid, label_cn in UZI_SCHOOL_FACTOR_SPECS:
        sc = _record(school_scores.get(sid))
        consensus = parse_non_boolean_float(sc.get("consensus"))
        avg_score = parse_non_boolean_float(sc.get("avg_score"))
        s_active = int(parse_non_boolean_float(sc.get("n_active")) or 0)
        s_members = int(parse_non_boolean_float(sc.get("n_members")) or 0)
        # Skip schools (n_active == 0 with members present) carry 0.0 placeholder in raw JSON; map them to None so factors are not skewed.
        norm_val = (
            round(_clamp(consensus), 2)
            if (consensus is not None and (s_active > 0 or s_members == 0))
            else None
        )
        factor_values[factor_key] = norm_val
        schools_detail.append(
            {
                "factor_key": factor_key,
                "school_id": sid,
                "label": str(sc.get("label") or label_cn),
                "consensus": round(_clamp(consensus), 2) if consensus is not None else None,
                "avg_score": round(_clamp(avg_score), 2) if avg_score is not None else None,
                "verdict": str(sc.get("verdict") or ""),
                "dominant_signal": str(sc.get("dominant_signal") or ""),
                "bullish": int(parse_non_boolean_float(sc.get("bullish")) or 0),
                "neutral": int(parse_non_boolean_float(sc.get("neutral")) or 0),
                "bearish": int(parse_non_boolean_float(sc.get("bearish")) or 0),
                "skip": int(parse_non_boolean_float(sc.get("skip")) or 0),
                "active": s_active,
                "members": s_members,
            }
        )

    return {
        "symbol": str(root.get("symbol") or synthesis.get("ticker") or ""),
        "name": str(synthesis.get("name") or root.get("name") or ""),
        "verdict_label": str(synthesis.get("verdict_label") or ""),
        "report_allowed": root.get("report_allowed"),
        "quality_status": str(root.get("quality_status") or ""),
        "factor_values": factor_values,
        "dimensions": dimensions_detail,
        "panel_summary": {
            "consensus": factor_values["uzi_panel_consensus"],
            "consensus_valid": bool(synthesis.get("consensus_valid") if synthesis.get("consensus_valid") is not None else panel.get("consensus_valid")),
            "bullish": bullish,
            "neutral": neutral,
            "bearish": bearish,
            "skip": skip,
            "active": active,
            "total": total_votes,
            "vote_distribution": _record(panel.get("vote_distribution")),
            "abstention_distribution": _record(panel.get("abstention_distribution")),
        },
        "schools": schools_detail,
    }


def summarize_uzi_factor_collection(
    items: Iterable[dict[str, Any]],
) -> dict[str, Any]:
    """Build stock-level factor list and weight-averaged portfolio factors from UZI results."""

    stocks: list[dict[str, Any]] = []
    for item in items:
        row = _record(item)
        extracted = extract_uzi_stock_factors(row)
        sym = str(extracted.get("symbol") or row.get("symbol") or "").strip()
        if not sym:
            continue
        weight = _first_number(row.get("weight"), row.get("effective_weight_pct"), row.get("fund_weight_pct"))
        weight_pct = round(weight * 100.0, 4) if (weight is not None and weight <= 1.0 and row.get("weight") is not None) else weight
        stocks.append(
            {
                **extracted,
                "symbol": sym,
                "name": str(row.get("name") or extracted.get("name") or sym),
                "weight_pct": round(float(weight_pct), 4) if weight_pct is not None else None,
            }
        )

    all_keys = list(stocks[0]["factor_values"].keys()) if stocks else []
    portfolio_factors: dict[str, float | None] = {}
    for key in all_keys:
        num = 0.0
        den = 0.0
        for st in stocks:
            val = parse_non_boolean_float(st["factor_values"].get(key))
            if val is None:
                continue
            w = parse_non_boolean_float(st.get("weight_pct"))
            eff_w = float(w) if (w is not None and w > 0) else 1.0
            num += val * eff_w
            den += eff_w
        portfolio_factors[key] = round(num / den, 2) if den > 0 else None

    return {
        "stocks": stocks,
        "portfolio_factors": portfolio_factors,
    }


def _unwrap_uzi_stock_result(payload: dict[str, Any]) -> dict[str, Any]:
    record = _record(payload)
    if _record(record.get("dimensions")) or _record(record.get("synthesis")) or _record(record.get("panel")):
        return record
    source = parse_factor_source(record)
    if source is not None:
        if source.dimensions or source.synthesis or source.panel:
            return source.public_payload()
        if source.results:
            return source.results[0].model_dump(exclude_unset=True)
    results = record.get("results")
    if isinstance(results, list) and results and isinstance(results[0], dict):
        return _record(results[0])
    return record


__all__ = [
    "CompositeScore",
    "ScoreBounds",
    "composite_fund_score",
    "extract_fund_factor_values",
    "extract_uzi_score",
    "extract_uzi_stock_factors",
    "fund_performance_score",
    "holding_stock_quality_score",
    "holding_structure_score",
    "point_in_time_available",
    "score_registered_factor",
    "summarize_uzi_factor_collection",
    "weighted_bounds",
]
