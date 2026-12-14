from __future__ import annotations

import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import call, mock_open, patch

from research_system.api.routes.report_signals import _extract_uzi_factors_from_runs, _list_uzi_runs
from research_system.strategies.contracts import (
    FORMAL_FACTOR_CATALOG,
    REGISTERED_HOLDING_FACTORS,
    StrategyDocumentV1,
)
from research_system.strategies.factors import (
    extract_uzi_stock_factors,
    holding_stock_quality_score,
    summarize_uzi_factor_collection,
)


def _sample_uzi_result(symbol: str = "688012.SH", *, score_bias: float = 0.0) -> dict:
    return {
        "symbol": symbol,
        "report_allowed": True,
        "quality_status": "degraded",
        "dimensions": {
            "fundamental_score": 68.7 + score_bias,
            "dimensions": {
                "1_financials": {"score": 7, "weight": 0.12, "label": "ROE 10%"},
                "2_kline": {"score": 6, "weight": 0.08, "label": "Stage 1"},
                "10_valuation": {"score": 9, "weight": 0.1, "label": "PE 51.6"},
                "14_moat": {"score": 8, "weight": 0.08, "label": "设备龙头"},
            },
        },
        "synthesis": {
            "ticker": symbol.split(".")[0],
            "name": "中微公司" if "688012" in symbol else "拓荆科技",
            "overall_score": 58.3 + score_bias,
            "fundamental_score": 68.7 + score_bias,
            "panel_consensus": 42.8 + score_bias,
            "consensus_valid": True,
            "verdict_label": "观望中性",
            "school_scores": {
                "A": {"label": "经典价值派", "consensus": 31.0, "avg_score": 36.5, "n_active": 6, "n_members": 6, "bullish": 2, "neutral": 0, "bearish": 4, "skip": 0},
                "B": {"label": "成长派", "consensus": 56.3 + score_bias, "avg_score": 50.9, "n_active": 9, "n_members": 9, "bullish": 2, "neutral": 6, "bearish": 1, "skip": 0},
                "G": {"label": "量化派", "consensus": 0.0, "avg_score": 0.0, "n_active": 0, "n_members": 4, "bullish": 0, "neutral": 0, "bearish": 0, "skip": 4},
            },
        },
        "panel": {
            "signal_distribution": {"bullish": 6, "neutral": 29, "bearish": 24, "skip": 5},
            "vote_distribution": {"avoid": 2, "n_a": 57, "skip": 5},
            "abstention_distribution": {"missing_model": 5},
        },
    }


class UziFactorExtractionTests(unittest.TestCase):
    def test_list_runs_stops_at_marker_across_chunk_boundary(self) -> None:
        size = 64 * 1024
        marker = b'"uzi_native_analysis"'
        with TemporaryDirectory() as tmp:
            run = Path(tmp) / "split"
            run.mkdir()
            (run / "artifact_board.jsonl").touch()
            board = mock_open(read_data=b"x" * (size - len(marker) + 1) + marker + b"x" * (2 * size))
            with patch.object(Path, "open", board):
                runs = _list_uzi_runs(Path(tmp))
            self.assertEqual([row["run_id"] for row in runs], ["split"])
            self.assertEqual(board.return_value.read.call_args_list, [call(size), call(size)])

    def test_catalog_registers_all_uzi_dims_panel_and_schools(self) -> None:
        self.assertGreaterEqual(len(FORMAL_FACTOR_CATALOG), 45)
        self.assertIn("uzi_dim_1_financials", REGISTERED_HOLDING_FACTORS)
        self.assertIn("uzi_panel_net_sentiment", REGISTERED_HOLDING_FACTORS)
        self.assertIn("uzi_school_B_growth", REGISTERED_HOLDING_FACTORS)

        doc = StrategyDocumentV1.model_validate(
            {
                "factor_weights": {
                    "holding_stock_quality": {
                        "uzi_overall_score": 0.5,
                        "uzi_dim_10_valuation": 0.25,
                        "uzi_school_B_growth": 0.25,
                    }
                }
            }
        )
        self.assertEqual(len(doc.factor_weights.holding_stock_quality), 3)

    def test_extract_uzi_stock_factors_normalizes_dims_sentiment_and_skipped_school(self) -> None:
        extracted = extract_uzi_stock_factors(_sample_uzi_result())
        fv = extracted["factor_values"]
        self.assertEqual(fv["uzi_dim_1_financials"], 70.0)
        self.assertEqual(fv["uzi_dim_10_valuation"], 90.0)
        self.assertEqual(fv["uzi_overall_score"], 58.3)
        self.assertAlmostEqual(fv["uzi_panel_bullish_ratio"], 6 / 59 * 100.0, places=1)
        self.assertAlmostEqual(fv["uzi_panel_bearish_ratio"], 24 / 59 * 100.0, places=1)
        self.assertIsNone(fv["uzi_school_G_quant"])
        self.assertEqual(fv["uzi_school_B_growth"], 56.3)

    def test_multi_factor_holding_stock_quality_score_and_workspace_run_reader(self) -> None:
        items = [
            {**_sample_uzi_result("688012.SH", score_bias=0.0), "status": "completed", "fund_weight_pct": 60.0},
            {**_sample_uzi_result("688072.SH", score_bias=10.0), "status": "completed", "fund_weight_pct": 40.0},
        ]
        bounds = holding_stock_quality_score(
            items,
            expected_count=2,
            factor_weights={
                "uzi_dim_10_valuation": 0.5,
                "uzi_school_B_growth": 0.5,
            },
        )
        # valuation=90, growth avg = 0.6*56.3 + 0.4*66.3 = 60.3 -> weighted = 75.15
        self.assertAlmostEqual(bounds.lower, 75.15, places=2)
        self.assertAlmostEqual(bounds.values["uzi_dim_10_valuation"], 90.0, places=2)
        self.assertAlmostEqual(bounds.values["uzi_school_B_growth"], 60.3, places=2)

        with TemporaryDirectory() as tmp:
            runs_root = Path(tmp) / "runs"
            run_dir = runs_root / "run-test-1"
            run_dir.mkdir(parents=True)
            artifacts = [
                {
                    "artifact_type": "research_report",
                    "content": {
                        "portfolio_holdings": [
                            {"ticker": "688012.SH", "name": "中微公司", "weight": 0.6},
                            {"ticker": "688072.SH", "name": "拓荆科技", "weight": 0.4},
                        ]
                    },
                },
                {
                    "artifact_type": "uzi_native_analysis",
                    "content": {
                        "profile": "medium",
                        "methodology_version": "3.9.4",
                        "results": items,
                    },
                },
            ]
            (run_dir / "artifact_board.jsonl").write_text(
                "\n".join(json.dumps(a, ensure_ascii=False) for a in artifacts),
                encoding="utf-8",
            )
            resp = _extract_uzi_factors_from_runs(runs_root, run_id="run-test-1")
            self.assertEqual(resp["source"]["run_id"], "run-test-1")
            self.assertEqual(len(resp["stocks"]), 2)
            self.assertAlmostEqual(resp["portfolio_factors"]["uzi_overall_score"], 62.3, places=2)


if __name__ == "__main__":
    unittest.main()
