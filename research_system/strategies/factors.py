from __future__ import annotations

from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from datetime import date
from typing import TypedDict

from research_system.common.numbers import first_float, parse_non_boolean_float
from research_system.common.records import parse_optional_list, parse_optional_record
from research_system.contracts.report_sources import HoldingReportSource
from research_system.strategies.contracts import (
    REGISTERED_HOLDING_FACTORS,
    UZI_DIMENSION_FACTOR_SPECS,
    UZI_SCHOOL_FACTOR_SPECS,
    StrategyDocumentV1,
)


class _ScoreRange(TypedDict):
    score_lower_bound: float
    score_upper_bound: float
    coverage: float
    confidence: float


class ScorePayload(_ScoreRange):
    values: dict[str, float | None]
    missing: list[str]


class CompositePayload(_ScoreRange):
    modules: dict[str, ScorePayload]


@dataclass(frozen=True)
class ScoreBounds:
    lower: float
    upper: float
    coverage: float
    confidence: float
    values: dict[str, float | None]
    missing: tuple[str, ...]

    def payload(self) -> ScorePayload:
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

    def payload(self) -> CompositePayload:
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


def score_registered_factor(name: str, raw_value: object) -> float | None:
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
            if (
                name in {"count_coverage", "weight_coverage", "lookthrough_completeness"}
                and 0 <= value <= 1
            ):
                value *= 100
            return _clamp(value)
        return None
    return round(_interpolate(value, points), 6)


def weighted_bounds(
    values: Mapping[str, float | None],
    weights: Mapping[str, float],
    *,
    confidence: float = 1.0,
) -> ScoreBounds:
    lower = 0.0
    observed_weight = 0.0
    missing: list[str] = []
    normalized_values: dict[str, float | None] = {}
    for name, weight in weights.items():
        raw = values.get(name)
        if raw is None:
            normalized_values[name] = None
            missing.append(name)
            continue
        value = _clamp(raw)
        normalized_values[name] = value
        lower += value * weight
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


def extract_fund_factor_values(payload: Mapping[str, object]) -> dict[str, float | None]:
    direct = _parse_record(payload.get("factor_values"))
    returns = _parse_record(payload.get("returns_pct"))
    risk = _parse_record(payload.get("risk"))
    benchmark = _parse_record(payload.get("benchmark"))
    comparison = _parse_record(payload.get("comparison"))
    values = {
        "year_1_return": first_float(
            direct.get("year_1_return"),
            returns.get("year_1"),
            payload.get("year_1_return_pct"),
        ),
        "since_inception_annualized": first_float(
            direct.get("since_inception_annualized"),
            risk.get("since_inception_annualized_return_pct"),
            risk.get("annualized_return_pct"),
            payload.get("annualized_return_pct"),
        ),
        "benchmark_excess_year_1": first_float(
            direct.get("benchmark_excess_year_1"),
            benchmark.get("excess_return_year_1_pct"),
            comparison.get("benchmark_excess_year_1_pct"),
            payload.get("benchmark_excess_year_1_pct"),
        ),
        "max_drawdown": first_float(
            direct.get("max_drawdown"),
            risk.get("max_drawdown_pct"),
            payload.get("max_drawdown_pct"),
        ),
        "volatility": first_float(
            direct.get("volatility"),
            risk.get("annualized_volatility_pct"),
            risk.get("volatility_pct"),
            payload.get("volatility_pct"),
        ),
        "fee": first_float(
            direct.get("fee"),
            payload.get("fee_pct"),
            _parse_record(payload.get("fees")).get("management_fee_pct"),
        ),
        "return_consistency": first_float(
            direct.get("return_consistency"),
            risk.get("positive_period_ratio"),
            risk.get("return_consistency_pct"),
            payload.get("return_consistency_pct"),
        ),
    }
    return {name: score_registered_factor(name, value) for name, value in values.items()}


def _report_confidence(row: Mapping[str, object]) -> float:
    confidence = parse_non_boolean_float(row.get("confidence"))
    return _unit(1.0 if confidence is None else confidence)


def fund_performance_score(payload: Mapping[str, object], document: StrategyDocumentV1) -> ScoreBounds:
    return weighted_bounds(
        extract_fund_factor_values(payload),
        document.factor_weights.fund_performance_risk,
        confidence=_report_confidence(payload),
    )


def _disclosed_weights(rows: list[dict[str, object]]) -> tuple[list[float], float] | None:
    raw = [first_float(row.get("effective_weight_pct"), row.get("fund_weight_pct")) for row in rows]
    weights = [value for value in raw if value is not None and value >= 0]
    if len(weights) != len(rows):
        return None
    total = sum(weights)
    return (weights, total) if total > 0 else None


def _is_available(row: Mapping[str, object]) -> bool:
    return str(row.get("status")) in {"completed", "available", "final"}


class _HoldingFactors:
    def __init__(self, weights: dict[str, float]) -> None:
        self.weights = weights
        self.legacy = set(weights) == {"uzi_overall_score"}
        self.sums = dict.fromkeys(weights, 0.0)
        self.observed = dict.fromkeys(weights, 0.0)

    def add(self, row: dict[str, object], weight: float) -> float | None:
        if self.legacy:
            score = extract_uzi_score(row)
            if score is not None:
                self.sums["uzi_overall_score"] += score * weight
                self.observed["uzi_overall_score"] += weight
            return score

        extracted = extract_uzi_stock_factors(row)["factor_values"]
        row_score = 0.0
        observed_weight = 0.0
        for name, factor_weight in self.weights.items():
            value = extracted.get(name)
            if value is None:
                continue
            clamped = _clamp(value)
            row_score += clamped * float(factor_weight)
            observed_weight += float(factor_weight)
            self.sums[name] += clamped * weight
            self.observed[name] += weight
        return None if observed_weight <= 0 else row_score

    def values(self) -> dict[str, float | None]:
        return {
            name: round(self.sums[name], 6) if observed > 0 else None
            for name, observed in self.observed.items()
        }


def holding_stock_quality_score(
    holdings: Iterable[Mapping[str, object]],
    *,
    expected_count: int,
    factor_weights: dict[str, float] | None = None,
) -> ScoreBounds:
    rows = [dict(row) for row in holdings]
    weights = dict(factor_weights or {"uzi_overall_score": 1.0})
    if expected_count <= 0:
        return ScoreBounds(0, 100, 0, 0, dict.fromkeys(weights), tuple(weights))

    disclosed = _disclosed_weights(rows)
    if disclosed is None:
        normalized = [1.0 / expected_count for _ in rows]
    else:
        # Missing top-N slots retain their mass even when the disclosed weights sum to 100%.
        raw, total = disclosed
        mass = min(1.0, len(rows) / expected_count)
        normalized = [value / total * mass for value in raw]

    factors = _HoldingFactors(weights)
    lower = 0.0
    observed_weight = 0.0
    confidences: list[float] = []
    for row, weight in zip(rows, normalized, strict=True):
        if not _is_available(row):
            continue
        score = factors.add(row, weight)
        if score is None:
            continue
        lower += score * weight
        observed_weight += weight
        confidences.append(_report_confidence(row))

    observed_count = len(confidences)
    coverage = min(1.0, observed_count / expected_count)
    if disclosed is not None:
        coverage = min(coverage, observed_weight)
    missing_weight = max(0.0, 1.0 - observed_weight)
    missing = tuple(
        name for name in weights if observed_count != expected_count or factors.observed[name] <= 0
    )
    return ScoreBounds(
        lower=_clamp(lower),
        upper=_clamp(lower + missing_weight * 100.0),
        coverage=_unit(coverage),
        confidence=_unit(min(min(confidences, default=0.0), coverage)),
        values=factors.values(),
        missing=missing,
    )


def holding_structure_score(
    *,
    holdings: Iterable[Mapping[str, object]],
    expected_count: int,
    disclosure_age_days: int | None,
    is_lookthrough: bool,
    document: StrategyDocumentV1,
) -> ScoreBounds:
    rows = [dict(row) for row in holdings]
    completed = [row for row in rows if _is_available(row)]
    count_coverage = len(completed) / expected_count if expected_count else 0.0
    disclosed = _disclosed_weights(rows)
    if disclosed is None:
        weight_coverage = None
        unsupported_weight = None
        concentration = None
    else:
        weights, total = disclosed
        pairs = list(zip(rows, weights, strict=True))
        weight_coverage = sum(weight for row, weight in pairs if row in completed) / total
        unsupported_weight = (
            sum(weight for row, weight in pairs if not row.get("supported", True)) / total
        )
        concentration = max(weights)
    values = {
        "count_coverage": score_registered_factor("count_coverage", count_coverage),
        "weight_coverage": score_registered_factor("weight_coverage", weight_coverage),
        "disclosure_freshness": _freshness_score(
            disclosure_age_days, document.quality_gates.max_holding_staleness_days
        ),
        "concentration_risk": None
        if concentration is None
        else _clamp(100.0 - max(0.0, concentration - 10.0) * 3.0),
        "lookthrough_completeness": 100.0
        if not is_lookthrough
        else score_registered_factor("lookthrough_completeness", weight_coverage),
        "unsupported_weight": None
        if unsupported_weight is None
        else _clamp(100.0 - unsupported_weight * 100.0),
    }
    return weighted_bounds(
        values,
        document.factor_weights.holding_structure_quality,
        confidence=min(
            count_coverage, weight_coverage if weight_coverage is not None else count_coverage
        ),
    )


def composite_fund_score(
    *,
    fund_payload: Mapping[str, object],
    holdings: Iterable[Mapping[str, object]],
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


def parse_factor_source(payload: Mapping[str, object]) -> HoldingReportSource | None:
    match payload.get("source"):
        case HoldingReportSource() as parsed:
            return parsed
        case dict() as source if source:
            return HoldingReportSource.from_db(source)
        case _:
            stored = payload.get("source_json")
            return HoldingReportSource.from_db(stored) if stored is not None else None


def extract_uzi_score(payload: Mapping[str, object]) -> float | None:
    direct = first_float(
        payload.get("uzi_overall_score"),
        payload.get("overall_score"),
        _parse_record(payload.get("synthesis")).get("overall_score"),
    )
    if direct is not None:
        return _clamp(direct)
    source = parse_factor_source(payload)
    if source is None:
        return None
    direct = first_float(
        source.uzi_overall_score,
        source.overall_score,
        source.synthesis.get("overall_score") if source.synthesis is not None else None,
    )
    if direct is not None:
        return _clamp(direct)
    for result in source.results:
        if result.synthesis is not None:
            score = first_float(result.synthesis.get("overall_score"))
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
            # A malformed publication date leaves the first-seen date as the next PIT evidence.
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


def _parse_record(value: object) -> dict[str, object]:
    return dict(value) if isinstance(value, dict) else {}


def _clamp(value: float) -> float:
    return min(100.0, max(0.0, float(value)))


def _unit(value: float) -> float:
    return min(1.0, max(0.0, float(value)))


class _DimensionScore(TypedDict):
    factor_key: str
    dimension_key: str
    label: str
    raw_score: float | None
    score: float | None
    weight: float | None
    summary: str


class _Votes(TypedDict):
    bullish: int
    neutral: int
    bearish: int
    skip: int


class _SchoolScore(_Votes):
    factor_key: str
    school_id: str
    label: str
    consensus: float | None
    avg_score: float | None
    verdict: str
    dominant_signal: str
    active: int
    members: int


class _PanelSummary(_Votes):
    consensus: float | None
    consensus_valid: bool
    active: int
    total: int
    vote_distribution: dict[str, object]
    abstention_distribution: dict[str, object]


class StockFactors(TypedDict):
    symbol: str
    name: str
    verdict_label: str
    report_allowed: object
    quality_status: str
    factor_values: dict[str, float | None]
    dimensions: list[_DimensionScore]
    panel_summary: _PanelSummary
    schools: list[_SchoolScore]


class WeightedStockFactors(StockFactors):
    weight_pct: float | None


class FactorCollection(TypedDict):
    stocks: list[WeightedStockFactors]
    portfolio_factors: dict[str, float | None]


def _parse_dimension_factors(
    dimensions: dict[str, object], factor_values: dict[str, float | None]
) -> list[_DimensionScore]:
    dims_inner = _parse_record(dimensions.get("dimensions")) or dimensions
    dimensions_detail: list[_DimensionScore] = []
    for factor_key, dim_key, label_cn in UZI_DIMENSION_FACTOR_SPECS:
        entry = _parse_record(dims_inner.get(dim_key))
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

    return dimensions_detail


def _parse_votes(row: Mapping[str, object]) -> _Votes:
    return {
        "bullish": int(parse_non_boolean_float(row.get("bullish")) or 0),
        "neutral": int(parse_non_boolean_float(row.get("neutral")) or 0),
        "bearish": int(parse_non_boolean_float(row.get("bearish")) or 0),
        "skip": int(parse_non_boolean_float(row.get("skip")) or 0),
    }


def _parse_panel_factors(
    panel: dict[str, object],
    synthesis: dict[str, object],
    schools: dict[str, dict[str, object]],
    factor_values: dict[str, float | None],
) -> tuple[_PanelSummary, dict[str, _Votes]]:
    distribution = _parse_votes(_parse_record(panel.get("signal_distribution")))
    bullish, neutral = distribution["bullish"], distribution["neutral"]
    bearish, skip = distribution["bearish"], distribution["skip"]
    active = bullish + neutral + bearish
    school_votes: dict[str, _Votes] = {}
    if active == 0:
        # The historical count retains panel skips and includes unregistered schools.
        for key, school in schools.items():
            votes = _parse_votes(school)
            school_votes[key] = votes
            bullish += votes["bullish"]
            neutral += votes["neutral"]
            bearish += votes["bearish"]
            skip += votes["skip"]
        active = bullish + neutral + bearish
    total_votes = active + skip

    factor_values["uzi_panel_bullish_ratio"] = (
        round(bullish / active * 100.0, 2) if active > 0 else None
    )
    factor_values["uzi_panel_bearish_ratio"] = (
        round(bearish / active * 100.0, 2) if active > 0 else None
    )
    factor_values["uzi_panel_net_sentiment"] = (
        round(_clamp(50.0 + ((bullish - bearish) / active) * 50.0), 2) if active > 0 else None
    )
    factor_values["uzi_panel_active_ratio"] = (
        round(active / total_votes * 100.0, 2) if total_votes > 0 else None
    )

    valid = synthesis.get("consensus_valid")
    summary: _PanelSummary = {
        "consensus": factor_values["uzi_panel_consensus"],
        "consensus_valid": bool(valid if valid is not None else panel.get("consensus_valid")),
        "bullish": bullish,
        "neutral": neutral,
        "bearish": bearish,
        "skip": skip,
        "active": active,
        "total": total_votes,
        "vote_distribution": _parse_record(panel.get("vote_distribution")),
        "abstention_distribution": _parse_record(panel.get("abstention_distribution")),
    }
    return summary, school_votes


def _parse_school_factors(
    schools: dict[str, dict[str, object]],
    votes: dict[str, _Votes],
    factor_values: dict[str, float | None],
) -> list[_SchoolScore]:
    schools_detail: list[_SchoolScore] = []
    for factor_key, sid, label_cn in UZI_SCHOOL_FACTOR_SPECS:
        sc = schools.get(sid, {})
        consensus = parse_non_boolean_float(sc.get("consensus"))
        avg_score = parse_non_boolean_float(sc.get("avg_score"))
        s_active = int(parse_non_boolean_float(sc.get("n_active")) or 0)
        s_members = int(parse_non_boolean_float(sc.get("n_members")) or 0)
        # A school whose members all skipped reports 0.0 as a placeholder.
        score = round(_clamp(consensus), 2) if consensus is not None else None
        factor_values[factor_key] = score if s_active > 0 or s_members == 0 else None
        counts = votes[sid] if sid in votes else _parse_votes(sc)
        schools_detail.append(
            {
                "factor_key": factor_key,
                "school_id": sid,
                "label": str(sc.get("label") or label_cn),
                "consensus": score,
                "avg_score": round(_clamp(avg_score), 2) if avg_score is not None else None,
                "verdict": str(sc.get("verdict") or ""),
                "dominant_signal": str(sc.get("dominant_signal") or ""),
                **counts,
                "active": s_active,
                "members": s_members,
            }
        )
    return schools_detail


def extract_uzi_stock_factors(payload: dict[str, object]) -> StockFactors:
    """Extract formal 0-100 quantitative factors from a stock's UZI analysis output."""

    return _parse_stock_factors(_parse_record(payload))


def _parse_stock_factors(row: dict[str, object]) -> StockFactors:
    root = _select_stock_result(row)
    synthesis = _parse_record(root.get("synthesis"))
    panel = _parse_record(root.get("panel"))
    dims_outer = _parse_record(root.get("dimensions"))
    factor_values: dict[str, float | None] = {}
    dimensions_detail = _parse_dimension_factors(dims_outer, factor_values)
    overall_score = extract_uzi_score(root)
    fundamental_score = first_float(
        synthesis.get("fundamental_score"),
        dims_outer.get("fundamental_score"),
    )
    panel_consensus = first_float(
        synthesis.get("panel_consensus"),
        panel.get("panel_consensus"),
    )
    factor_values["uzi_overall_score"] = round(overall_score, 2) if overall_score is not None else None
    factor_values["uzi_fundamental_score"] = (
        round(_clamp(fundamental_score), 2) if fundamental_score is not None else None
    )
    factor_values["uzi_panel_consensus"] = (
        round(_clamp(panel_consensus), 2) if panel_consensus is not None else None
    )

    school_scores = _parse_record(synthesis.get("school_scores")) or _parse_record(
        panel.get("school_scores")
    )
    schools = {key: _parse_record(value) for key, value in school_scores.items()}
    summary, votes = _parse_panel_factors(panel, synthesis, schools, factor_values)
    schools_detail = _parse_school_factors(schools, votes, factor_values)
    return {
        "symbol": str(root.get("symbol") or synthesis.get("ticker") or ""),
        "name": str(synthesis.get("name") or root.get("name") or ""),
        "verdict_label": str(synthesis.get("verdict_label") or ""),
        "report_allowed": root.get("report_allowed"),
        "quality_status": str(root.get("quality_status") or ""),
        "factor_values": factor_values,
        "dimensions": dimensions_detail,
        "panel_summary": summary,
        "schools": schools_detail,
    }


def summarize_uzi_factor_collection(
    items: Iterable[dict[str, object]],
) -> FactorCollection:
    """Build stock-level factor list and weight-averaged portfolio factors from UZI results."""

    stocks = _parse_weighted_stocks(items)

    all_keys = list(stocks[0]["factor_values"].keys()) if stocks else []
    portfolio_factors: dict[str, float | None] = {}
    for key in all_keys:
        num = 0.0
        den = 0.0
        for st in stocks:
            val = st["factor_values"][key]
            if val is None:
                continue
            w = st["weight_pct"]
            eff_w = w if w is not None and w > 0 else 1.0
            num += val * eff_w
            den += eff_w
        portfolio_factors[key] = round(num / den, 2) if den > 0 else None

    return {
        "stocks": stocks,
        "portfolio_factors": portfolio_factors,
    }


def _parse_weighted_stocks(items: Iterable[dict[str, object]]) -> list[WeightedStockFactors]:
    stocks: list[WeightedStockFactors] = []
    for item in items:
        row = _parse_record(item)
        extracted = _parse_stock_factors(row)
        sym = (extracted["symbol"] or str(row.get("symbol") or "")).strip()
        if not sym:
            continue
        weight = first_float(
            row.get("weight"), row.get("effective_weight_pct"), row.get("fund_weight_pct")
        )
        weight_pct = (
            round(weight * 100.0, 4)
            if (weight is not None and weight <= 1.0 and row.get("weight") is not None)
            else weight
        )
        stock: WeightedStockFactors = {
            **extracted,
            "weight_pct": round(weight_pct, 4) if weight_pct is not None else None,
        }
        stock["symbol"] = sym
        stock["name"] = str(row.get("name") or extracted["name"] or sym)
        stocks.append(stock)

    return stocks


def _select_stock_result(record: dict[str, object]) -> dict[str, object]:
    content = (record.get(key) for key in ("dimensions", "synthesis", "panel"))
    if any(isinstance(value, dict) and value for value in content):
        return record
    source = parse_factor_source(record)
    if source is not None:
        if source.dimensions or source.synthesis or source.panel:
            return source.public_payload()
        if source.results:
            return source.results[0].model_dump(exclude_unset=True)
    results = parse_optional_list(record.get("results"))
    first = parse_optional_record(results[0]) if results else None
    return dict(first) if first is not None else record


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
