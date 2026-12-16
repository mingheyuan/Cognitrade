from __future__ import annotations

from collections.abc import Mapping
from unittest.mock import patch

from domain_packs.finance_ashare.subagents import uzi_392_native_methods as methods


def quality_gaps(
    method: str, data: Mapping[str, object], options: dict[str, object]
) -> list[str]:
    raw = {
        "ticker": "600000",
        "market": "A",
        "dimensions": {key: {"data": value} for key, value in data.items()},
    }
    with patch.object(methods, "build_uzi_raw", return_value=raw):
        outcome = methods.execute_native_method(
            method, [], ["600000"], inputs={"method_assumptions": {method: options}}
        )
    gaps: list[str] = outcome["results"][0]["data_gap"]
    return gaps


def test_morning_note_distinguishes_the_valuation_source_from_its_display() -> None:
    data = {
        "0_basic": {"price": 12},
        "10_valuation": {"pe": 8},
        "2_kline": {"stage": "Stage 2"},
        "12_capital_flow": {"main_5d": 0},
        "16_lhb": {"events": []},
        "17_sentiment": {"thermometer_value": 0},
    }
    gaps = quality_gaps("morning_note", data, {})
    assert gaps[0] == "native_source_limitation:morning_note.basic_pe_display"
    assert "observation_missing:pe" not in gaps
    assert "observation_missing:12_capital_flow.main_flow" not in gaps


def test_growth_screen_counts_numeric_values_and_keeps_gap_order() -> None:
    data = {
        "1_financials": {
            "revenue_history": ["1,000", "2.5%", "—", True, "N/A"],
            "roe_history": [0],
            "net_profit_history": ["bad"],
        }
    }
    gaps = quality_gaps("quantitative_screen", data, {"style": "growth"})
    assert gaps[:3] == [
        "observation_missing:1_financials.revenue_history_4y",
        "observation_missing:1_financials.net_profit_history",
        "native_source_limitation:gross_margin_expanding_unimplemented",
    ]


def test_quality_screen_requires_four_numeric_moat_scores() -> None:
    data = {
        "1_financials": {
            "roe_history": [0, 0, 0, 0, 0],
            "revenue_history": [0],
            "net_profit_history": [1],
            "financial_health": {"debt_ratio": 0},
            "operating_cash_flow_yi": 0,
        },
        "14_moat": {
            "scores": {
                "scale": 0,
                "switching": "N/A",
                "network": "2",
                "intangible": True,
            }
        },
    }
    gaps = quality_gaps("quantitative_screen", data, {})
    assert gaps[:2] == [
        "observation_missing:14_moat.scores.intangible",
        "observation_missing:14_moat.scores.switching",
    ]
    assert "observation_missing:1_financials.roe_history_5y" not in gaps


def test_model_update_reports_proxy_before_unavailable_baselines() -> None:
    gaps = quality_gaps(
        "model_update",
        {"0_basic": {"price": 1}, "1_financials": {"revenue_history": [12]}},
        {"rev_growth": 0.02, "gross_margin": 0.25, "beta": 1.2},
    )
    assert gaps[:4] == [
        "native_proxy_used:dcf.fcf_from_net_income",
        "observation_missing:model_update.rev_growth_baseline",
        "observation_missing:model_update.gross_margin_baseline",
        "native_source_limitation:model_update.beta_baseline",
    ]


def test_earnings_preview_prioritizes_missing_consensus() -> None:
    gaps = quality_gaps(
        "earnings_preview",
        {
            "0_basic": {"name": "example"},
            "1_financials": {"roe_history": [1]},
            "6_research": {"placeholder": True},
        },
        {},
    )
    assert gaps[:3] == [
        "native_fallback_used:earnings_preview.consensus",
        "observation_missing:1_financials.revenue_history",
        "observation_missing:1_financials.net_profit_history",
    ]
