from __future__ import annotations

from research_system.strategies.factors import (
    extract_uzi_stock_factors,
    summarize_uzi_factor_collection,
)


def test_vote_rollup_preserves_panel_skips_and_unlisted_school_votes() -> None:
    result = extract_uzi_stock_factors(
        {
            "panel": {"signal_distribution": {"skip": 2}},
            "synthesis": {
                "school_scores": {
                    "A": {"bullish": 1, "neutral": 1, "skip": 2},
                    "unlisted": {"bearish": 2, "skip": 1},
                }
            },
        }
    )
    summary = result["panel_summary"]
    assert (summary["bullish"], summary["neutral"], summary["bearish"]) == (1, 1, 2)
    assert (summary["active"], summary["skip"], summary["total"]) == (4, 5, 9)
    assert result["factor_values"]["uzi_panel_active_ratio"] == 44.44
    assert result["factor_values"]["uzi_panel_net_sentiment"] == 37.5
    assert result["schools"][0]["bullish"] == 1
    assert len(result["schools"]) == 9


def test_panel_votes_take_precedence_while_synthesis_can_reject_consensus() -> None:
    result = extract_uzi_stock_factors(
        {
            "panel": {
                "signal_distribution": {"bullish": 2, "bearish": 1},
                "consensus_valid": True,
            },
            "synthesis": {
                "consensus_valid": False,
                "school_scores": {"A": {"bearish": 5}},
            },
        }
    )
    assert result["panel_summary"]["consensus_valid"] is False
    assert result["panel_summary"]["bearish"] == 1
    assert result["schools"][0]["bearish"] == 5
    assert result["factor_values"]["uzi_panel_bullish_ratio"] == 66.67


def test_empty_school_and_abstaining_school_differ_for_zero_consensus() -> None:
    result = extract_uzi_stock_factors(
        {
            "panel": {
                "school_scores": {
                    "A": {"consensus": 0, "n_members": 2, "n_active": 0},
                    "B": {"consensus": 0, "n_members": 0, "n_active": 0},
                }
            }
        }
    )
    assert result["schools"][0]["consensus"] == 0.0
    assert result["factor_values"]["uzi_school_A_value"] is None
    assert result["factor_values"]["uzi_school_B_growth"] == 0.0


def test_nested_dimensions_retain_raw_scores_and_use_clamped_factor_values() -> None:
    projected = extract_uzi_stock_factors(
        {
            "source_json": {
                "results": [
                    {
                        "dimensions": {
                            "dimensions": {
                                "1_financials": {"score": "10.5", "weight": "0.25"}
                            }
                        }
                    }
                ]
            }
        }
    )
    first = projected["dimensions"][0]
    assert (first["raw_score"], first["weight"], first["score"]) == (10.5, 0.25, 100.0)
    assert projected["factor_values"]["uzi_dim_1_financials"] == 100.0
    assert projected["factor_values"]["uzi_dim_2_kline"] is None


def test_weighted_collection_counts_only_observed_factor_values() -> None:
    rows = [
        {"symbol": "ABC", "weight": 0.25, "synthesis": {"overall_score": 80}},
        {
            "symbol": "DEF",
            "effective_weight_pct": 75,
            "synthesis": {"overall_score": 40, "fundamental_score": 90},
        },
    ]
    result = summarize_uzi_factor_collection(iter(rows))
    assert [s["weight_pct"] for s in result["stocks"]] == [25.0, 75.0]
    assert result["portfolio_factors"]["uzi_overall_score"] == 50.0
    assert result["portfolio_factors"]["uzi_fundamental_score"] == 90.0
    assert result["portfolio_factors"]["uzi_panel_bearish_ratio"] is None
