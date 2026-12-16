from __future__ import annotations

from collections import defaultdict
from collections.abc import Iterable, Mapping
from datetime import UTC, date, datetime
from typing import TypedDict, cast

from research_system.common.numbers import to_float

FUND_METHODOLOGY_VERSION = "uzi-3.9.4-fund-selection-v4"

_COMPONENTS: tuple[tuple[str, float, bool], ...] = (
    ("return_1y", 0.20, True),
    ("return_3y_annualized", 0.15, True),
    ("benchmark_excess_1y", 0.15, True),
    ("max_drawdown", 0.20, True),
    ("volatility", 0.15, False),
    ("fee", 0.05, False),
    ("return_consistency", 0.10, True),
)
_TOTAL_COMPONENT_WEIGHT = sum(weight for _component, weight, _direction in _COMPONENTS)


class _Candidate(TypedDict):
    fund_code: str
    fund_name: str
    fund_type: object
    as_of: object
    unit_nav: object
    returns_pct: dict[str, object]
    risk: dict[str, object]
    fee_pct: object
    metrics: dict[str, float]
    top_holdings: list[object]
    holdings_period: object
    top10_concentration_pct: object
    holdings_source: object
    asset_allocation: list[object]
    asset_allocation_period: object
    bond_holdings: list[object]
    target_fund_holdings: list[object]
    target_fund_period: object
    target_fund_source_ref: object
    lookthrough_holdings: list[object]
    lookthrough_period: object
    holdings_coverage: dict[str, object]
    benchmark_definition: object
    benchmark_performance: list[object]
    manager_tenures: list[object]
    scale_history: list[object]
    scale_change: dict[str, object]
    data_gap: list[str]


class _EvaluatedFund(_Candidate):
    comparison_group: str
    score: float | None
    score_coverage: float
    score_components: list[dict[str, object]]
    selection_eligible: bool
    rank: int | None
    quality_status: str


def _parse_fund_rows(value: object) -> list[object]:
    return list(cast(Iterable[object], value or []))


def _parse_fund_fields(value: object) -> dict[str, object]:
    return dict(cast(Mapping[str, object], value or {}))


def _parse_fund_gaps(value: object) -> list[str]:
    return list(cast(Iterable[str], value or []))


def _parse_funds(value: object) -> list[dict[str, object]]:
    rows = cast(Iterable[object], value or [])
    return [dict(row) for row in rows if isinstance(row, dict)]


def build_fund_analysis(snapshot: Mapping[str, object]) -> dict[str, object]:
    """Analyze one fund absolutely or rank comparable funds from observed evidence."""

    funds = _parse_funds(snapshot.get("funds"))
    analysis_mode = _parse_analysis_mode(snapshot.get("analysis_mode"), len(funds))
    candidates = [_parse_fund_candidate(row) for row in funds]
    groups: dict[str, list[_Candidate]] = defaultdict(list)
    for candidate in candidates:
        groups[_comparison_group(candidate)].append(candidate)

    evaluated: list[_EvaluatedFund] = []
    analysis_gaps: list[str] = _parse_fund_gaps(snapshot.get("data_gap"))
    for group_name, rows in groups.items():
        if analysis_mode == "single_fund":
            evaluated.extend(_evaluate_single_candidate(row, group_name) for row in rows)
            continue
        component_values = _component_values(rows)
        evaluated.extend(
            _evaluate_comparison_candidate(row, group_name, rows, component_values) for row in rows
        )

    if analysis_mode == "comparison":
        _rank_comparison_groups(evaluated, groups)

    evaluated.sort(
        key=lambda row: (
            row["rank"] is None,
            row["rank"],
            row["fund_code"],
        )
    )
    recommendations = _recommendations(evaluated) if analysis_mode == "comparison" else []
    if analysis_mode == "comparison" and not recommendations:
        analysis_gaps.append("no_fund_met_selection_evidence_gate")
    if analysis_mode == "single_fund" and not evaluated:
        analysis_gaps.append("no_fund_available_for_analysis")

    return {
        "methodology_version": FUND_METHODOLOGY_VERSION,
        "analysis_mode": analysis_mode,
        "fund_category": snapshot.get("fund_category"),
        "investment_cycle": snapshot.get("investment_cycle"),
        "candidate_count": len(evaluated),
        "candidates": evaluated,
        "recommendations": recommendations,
        "selection_policy": {
            "description": (
                "单只基金独立评估，不要求可比样本、不生成横向排名；长期年化收益优先使用近三年真实收益，历史不足三年时使用成立以来真实收益。"
                if analysis_mode == "single_fund"
                else "同类基金横向比较；长期年化收益优先使用近三年真实收益，基金历史不足三年时使用成立以来真实收益按实际观测期年化。"
            ),
            "comparison_required": analysis_mode == "comparison",
            "minimum_score_coverage": 0.6,
            "minimum_comparable_sample": 2,
            "components": [
                {
                    "id": component,
                    "weight": weight,
                    "direction": "higher" if higher else "lower",
                }
                for component, weight, higher in _COMPONENTS
            ],
            "non_imputation_rule": "缺失字段不补 0、不补中性值；成立以来年化仅使用完整真实净值区间及真实累计收益，不构造历史。",
        },
        "quality_status": _analysis_quality(
            mode=analysis_mode,
            evaluated=evaluated,
            recommendations=recommendations,
            analysis_gaps=analysis_gaps,
        ),
        "data_gap": list(dict.fromkeys(analysis_gaps)),
        "provider_errors": _parse_fund_rows(snapshot.get("provider_errors")),
        "generated_at": datetime.now(UTC).isoformat(),
    }


def _parse_analysis_mode(value: object, fund_count: int) -> str:
    mode = str(value or "").strip()
    if mode in {"single_fund", "comparison"}:
        return mode
    return "single_fund" if fund_count == 1 else "comparison"


def _component_values(rows: list[_Candidate]) -> dict[str, list[float]]:
    return {
        component: [row["metrics"][component] for row in rows if component in row["metrics"]]
        for component, _weight, _higher_is_better in _COMPONENTS
    }


def _observed_coverage(row: _Candidate) -> float:
    observed_weight = sum(
        weight for component, weight, _higher_is_better in _COMPONENTS if component in row["metrics"]
    )
    return round(observed_weight / _TOTAL_COMPONENT_WEIGHT, 4)


def _evaluate_single_candidate(row: _Candidate, group_name: str) -> _EvaluatedFund:
    coverage = _observed_coverage(row)
    gaps = row["data_gap"].copy()
    if coverage < 0.6:
        gaps.append("fund_analysis_evidence_coverage_below_60pct")
    return {
        **row,
        "comparison_group": group_name,
        "score": None,
        "score_coverage": coverage,
        "score_components": [],
        "selection_eligible": False,
        "rank": None,
        "data_gap": list(dict.fromkeys(gaps)),
        "quality_status": _candidate_quality(
            has_metrics=bool(row["metrics"]),
            is_available=coverage >= 0.6 and not gaps,
        ),
    }


def _evaluate_comparison_candidate(
    row: _Candidate,
    group_name: str,
    peers: list[_Candidate],
    component_values: dict[str, list[float]],
) -> _EvaluatedFund:
    score_parts: list[dict[str, object]] = []
    observed_weight = 0.0
    weighted_score = 0.0
    for component, weight, higher_is_better in _COMPONENTS:
        value = row["metrics"].get(component)
        percentile = _percentile(
            value,
            component_values[component],
            higher_is_better=higher_is_better,
        )
        if percentile is None:
            continue
        observed_weight += weight
        weighted_score += percentile * weight
        score_parts.append(
            {
                "component": component,
                "value": value,
                "weight": weight,
                "percentile": round(percentile, 4),
            }
        )

    score = round(weighted_score / observed_weight, 2) if observed_weight > 0 else None
    coverage = round(observed_weight / _TOTAL_COMPONENT_WEIGHT, 4)
    selection_eligible = score is not None and coverage >= 0.6 and len(peers) >= 2
    gaps = row["data_gap"].copy()
    if len(peers) < 2:
        gaps.append("comparable_fund_sample_too_small")
    if coverage < 0.6:
        gaps.append("fund_score_evidence_coverage_below_60pct")
    return {
        **row,
        "comparison_group": group_name,
        "score": score,
        "score_coverage": coverage,
        "score_components": score_parts,
        "selection_eligible": selection_eligible,
        "rank": None,
        "data_gap": list(dict.fromkeys(gaps)),
        "quality_status": _candidate_quality(
            has_metrics=bool(row["metrics"]),
            is_available=selection_eligible and not gaps,
        ),
    }


def _candidate_quality(*, has_metrics: bool, is_available: bool) -> str:
    if is_available:
        return "available"
    return "degraded" if has_metrics else "data_gap"


def _rank_comparison_groups(
    evaluated: list[_EvaluatedFund],
    groups: dict[str, list[_Candidate]],
) -> None:
    for group_name in groups:
        group_rows = [row for row in evaluated if row["comparison_group"] == group_name]
        ranked = sorted(
            [row for row in group_rows if row["selection_eligible"]],
            key=lambda row: cast(float, row["score"]),
            reverse=True,
        )
        for rank, row in enumerate(ranked, start=1):
            row["rank"] = rank


def _recommendations(evaluated: list[_EvaluatedFund]) -> list[dict[str, object]]:
    return [
        {
            "fund_code": row["fund_code"],
            "fund_name": row["fund_name"],
            "fund_type": row["fund_type"],
            "comparison_group": row["comparison_group"],
            "rank": row["rank"],
            "score": row["score"],
            "score_coverage": row["score_coverage"],
            "reason": _selection_reason(row),
            "risk": _risk_summary(row),
        }
        for row in evaluated
        if row["rank"] is not None and row["rank"] <= 3
    ]


def _analysis_quality(
    *,
    mode: str,
    evaluated: list[_EvaluatedFund],
    recommendations: list[dict[str, object]],
    analysis_gaps: list[str],
) -> str:
    has_candidate_gaps = any(row["data_gap"] for row in evaluated)
    available_result = evaluated if mode == "single_fund" else recommendations
    if available_result and not analysis_gaps and not has_candidate_gaps:
        return "available"
    return "degraded" if evaluated else "data_gap"


def _return_consistency(returns: Mapping[str, object]) -> float | None:
    observed = [
        value
        for key in ("month_3", "month_6", "year_1", "year_2", "year_3")
        if (value := to_float(returns.get(key))) is not None
    ]
    if not observed:
        return None
    return round(sum(value > 0 for value in observed) / len(observed) * 100.0, 4)


def _parse_benchmark_excess(benchmark: list[object]) -> float | None:
    for entry in benchmark:
        if isinstance(entry, dict) and str(entry.get("period") or "").replace(" ", "") in {
            "近1年",
            "1年",
        }:
            return to_float(entry.get("excess_return_pct"))
    return None


def _parse_holdings_coverage(row: Mapping[str, object]) -> dict[str, object]:
    holdings_coverage = _parse_fund_fields(row.get("holdings_coverage"))
    if not holdings_coverage:
        fund_text = f"{row.get('fund_name') or ''} {row.get('fund_type') or ''}".casefold()
        is_fund_of_funds = "联接" in fund_text or "fof" in fund_text
        target_status = "unavailable" if is_fund_of_funds else "not_applicable"
        holdings_coverage = {
            "asset_allocation": "unavailable",
            "direct_equity": "available" if row.get("top_holdings") else "unavailable",
            "bond": "unavailable",
            "target_fund": target_status,
            "lookthrough": target_status,
            "is_fund_of_funds": is_fund_of_funds,
        }
    return holdings_coverage


def _parse_fund_candidate(row: Mapping[str, object]) -> _Candidate:
    returns = _parse_fund_fields(row.get("returns_pct"))
    risk = _parse_fund_fields(row.get("risk"))
    annualized_return = _long_term_annualized_return(returns, risk)
    consistency = _return_consistency(returns)
    benchmark = _parse_fund_rows(row.get("benchmark_performance"))
    metrics = {
        "return_1y": to_float(returns.get("year_1")),
        # Keep the established artifact field for contract continuity.  The UI
        # distinguishes the normal three-year basis from the since-inception
        # fallback by checking whether returns_pct.year_3 is present.
        "return_3y_annualized": annualized_return,
        "benchmark_excess_1y": _parse_benchmark_excess(benchmark),
        # A less-negative drawdown is better, so the raw value can use the normal higher-is-better rank.
        "max_drawdown": to_float(risk.get("max_drawdown_pct")),
        "volatility": to_float(risk.get("annualized_volatility_pct")),
        "fee": to_float(row.get("fee_pct")),
        "return_consistency": consistency,
    }
    data_gap = _parse_fund_gaps(row.get("data_gap"))
    data_gap.extend(key for key, value in metrics.items() if value is None)
    holdings_coverage = _parse_holdings_coverage(row)
    return {
        "fund_code": str(row.get("fund_code") or ""),
        "fund_name": str(row.get("fund_name") or row.get("fund_code") or ""),
        "fund_type": row.get("fund_type"),
        "as_of": row.get("as_of"),
        "unit_nav": row.get("unit_nav"),
        "returns_pct": returns,
        "risk": risk,
        "fee_pct": row.get("fee_pct"),
        "metrics": {key: value for key, value in metrics.items() if value is not None},
        "top_holdings": _parse_fund_rows(row.get("top_holdings")),
        "holdings_period": row.get("holdings_period"),
        "top10_concentration_pct": row.get("top10_concentration_pct"),
        "holdings_source": row.get("holdings_source"),
        "asset_allocation": _parse_fund_rows(row.get("asset_allocation")),
        "asset_allocation_period": row.get("asset_allocation_period"),
        "bond_holdings": _parse_fund_rows(row.get("bond_holdings")),
        "target_fund_holdings": _parse_fund_rows(row.get("target_fund_holdings")),
        "target_fund_period": row.get("target_fund_period"),
        "target_fund_source_ref": row.get("target_fund_source_ref"),
        "lookthrough_holdings": _parse_fund_rows(row.get("lookthrough_holdings")),
        "lookthrough_period": row.get("lookthrough_period"),
        "holdings_coverage": holdings_coverage,
        "benchmark_definition": row.get("benchmark_definition"),
        "benchmark_performance": benchmark,
        "manager_tenures": _parse_fund_rows(row.get("manager_tenures")),
        "scale_history": _parse_fund_rows(row.get("scale_history")),
        "scale_change": _parse_fund_fields(row.get("scale_change")),
        "data_gap": list(dict.fromkeys(data_gap)),
    }


def _long_term_annualized_return(
    returns: Mapping[str, object],
    risk: Mapping[str, object],
) -> float | None:
    trailing_three_year = to_float(returns.get("year_3"))
    if trailing_three_year is not None and trailing_three_year > -100:
        value: float = ((1.0 + trailing_three_year / 100.0) ** (1.0 / 3.0) - 1.0) * 100.0
        return round(value, 4)

    period_start = _parse_observation_date(risk.get("period_start"))
    period_end = _parse_observation_date(risk.get("period_end"))
    if period_start is None or period_end is None or period_end <= period_start:
        return None
    observation_years = (period_end - period_start).days / 365.2425

    # Prefer the provider's true since-inception total return because it can
    # include distributions that are not represented by unit NAV alone.  The
    # complete NAV interval supplies the real observation length.  If the
    # ranking source omits that field too, fall back to the observed NAV return.
    period_return = to_float(returns.get("since_inception"))
    if period_return is None:
        period_return = to_float(risk.get("period_return_pct"))
    if period_return is None or period_return <= -100:
        return None
    value = ((1.0 + period_return / 100.0) ** (1.0 / observation_years) - 1.0) * 100.0
    return round(value, 4)


def _parse_observation_date(value: object) -> date | None:
    try:
        observed = datetime.fromisoformat(str(value)).date()
    except (TypeError, ValueError):
        # An invalid bound leaves no observation period for annualization.
        observed = None
    return observed


def _comparison_group(row: _Candidate) -> str:
    fund_type = str(row["fund_type"] or "未分类").strip()
    for separator in ("-", "—", "/"):
        if separator in fund_type:
            fund_type = fund_type.split(separator, 1)[0].strip()
    return fund_type or "未分类"


def _percentile(value: float | None, peers: list[float], *, higher_is_better: bool) -> float | None:
    if value is None or len(peers) < 2:
        return None
    ordered = sorted(peers, reverse=not higher_is_better)
    better = sum(1 for peer in ordered if (peer < value if higher_is_better else peer > value))
    equal = sum(1 for peer in ordered if peer == value)
    # Mid-rank percentile; it is only defined for an actual comparable sample.
    return (better + max(equal - 1, 0) / 2) / (len(ordered) - 1) * 100.0


def _selection_reason(row: _EvaluatedFund) -> str:
    metrics = row["metrics"]
    parts: list[str] = []
    if metrics.get("return_1y") is not None:
        parts.append(f"近1年收益 {metrics['return_1y']:.2f}%")
    if metrics.get("max_drawdown") is not None:
        parts.append(f"样本期最大回撤 {metrics['max_drawdown']:.2f}%")
    if metrics.get("benchmark_excess_1y") is not None:
        parts.append(f"近1年相对基准 {metrics['benchmark_excess_1y']:+.2f}%")
    parts.append(f"证据覆盖 {row['score_coverage'] * 100:.0f}%")
    return "；".join(parts)


def _risk_summary(row: _EvaluatedFund) -> str:
    risk = row["risk"]
    concentration = to_float(row["top10_concentration_pct"])
    parts: list[str] = []
    volatility = risk.get("annualized_volatility_pct")
    if volatility is not None:
        parts.append(f"年化波动 {float(cast(float | str, volatility)):.2f}%")
    if concentration is not None:
        parts.append(f"前十大持仓 {concentration:.2f}%")
    scale_change = row["scale_change"]
    if (change := to_float(scale_change.get("total_share_change_pct"))) is not None:
        parts.append(f"最新份额变化 {change:+.2f}%")
    if row["data_gap"]:
        parts.append(f"仍有 {len(row['data_gap'])} 项数据缺口")
    return "；".join(parts) or "暂无足够风险字段"


__all__ = ["FUND_METHODOLOGY_VERSION", "build_fund_analysis"]
