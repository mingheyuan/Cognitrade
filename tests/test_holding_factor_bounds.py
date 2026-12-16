from __future__ import annotations

import pytest

from research_system.strategies.contracts import StrategyDocumentV1
from research_system.strategies.factors import (
    holding_stock_quality_score,
    holding_structure_score,
)


def test_undisclosed_slots_and_failed_reports_keep_their_weight() -> None:
    rows = [
        {"status": "completed", "effective_weight_pct": 75, "uzi_overall_score": 80},
        {"status": "failed", "effective_weight_pct": 25, "uzi_overall_score": 90},
    ]
    result = holding_stock_quality_score(rows, expected_count=4)
    assert (result.lower, result.upper) == (30.0, 92.5)
    assert result.coverage == result.confidence == 0.25
    assert result.values == {"uzi_overall_score": 30.0}
    assert result.missing == ("uzi_overall_score",)


def test_zero_weight_is_distinct_from_an_absent_disclosure() -> None:
    rows = [
        {
            "status": "completed",
            "effective_weight_pct": 0,
            "fund_weight_pct": 75,
            "uzi_overall_score": 80,
        },
        {"status": "failed", "effective_weight_pct": 25},
    ]
    result = holding_stock_quality_score(rows, expected_count=2)
    assert result.coverage == result.confidence == result.lower == 0.0
    assert result.upper == 100.0
    assert result.values == {"uzi_overall_score": None}
    assert result.missing == ("uzi_overall_score",)


@pytest.mark.parametrize("missing", [None, -1, "invalid", False])
def test_unreliable_weight_uses_slot_coverage_but_has_no_structure_weight(
    missing: object,
) -> None:
    rows = [
        {
            "status": "final",
            "fund_weight_pct": 75,
            "uzi_overall_score": 80,
            "confidence": 0.2,
        },
        {"status": "failed", "effective_weight_pct": missing},
    ]
    quality = holding_stock_quality_score(rows, expected_count=2)
    assert (quality.lower, quality.upper, quality.coverage, quality.confidence) == (
        40.0,
        90.0,
        0.5,
        0.2,
    )
    structure = holding_structure_score(
        holdings=rows,
        expected_count=2,
        disclosure_age_days=10,
        is_lookthrough=True,
        document=StrategyDocumentV1(),
    )
    assert structure.values["count_coverage"] == 50.0
    assert structure.values["weight_coverage"] is None
    assert structure.values["lookthrough_completeness"] is None
    assert structure.values["unsupported_weight"] is None


def test_partial_multi_factor_report_counts_only_observed_scores() -> None:
    row = {
        "status": "available",
        "effective_weight_pct": 10,
        "source_json": {"synthesis": {"overall_score": 70}},
    }
    quality = holding_stock_quality_score(
        [row],
        expected_count=1,
        factor_weights={"uzi_overall_score": 0.4, "uzi_dim_2_kline": 0.6},
    )
    assert quality.values == {"uzi_overall_score": 70.0, "uzi_dim_2_kline": None}
    assert quality.missing == ("uzi_dim_2_kline",)
    assert quality.lower == quality.upper == 28.0
    assert quality.coverage == 1.0
