from importlib import import_module
from unittest.mock import patch

from domain_packs.finance_ashare.vendor.uzi_3_9_2.runtime import Uzi392FetcherRuntime


def test_null_roe_history_and_risk_features(tmp_path):
    Uzi392FetcherRuntime(workspace_root=tmp_path)
    score_fns = import_module("lib.pipeline.score_fns")
    fin = {"roe": 18, "roe_history": [None]}
    raw = {"ticker": "600519.SH", "dimensions": {"1_financials": {"data": fin}}}
    scores = score_fns.score_dimensions(raw)
    assert "ROE 0.0%" in scores["dimensions"]["1_financials"]["label"]

    # Force the risk calculation that runs only without any low scores.
    scores["dimensions"] = {"1_financials": {"score": 6, "weight": 5}}
    features = {"pe": None, "debt_ratio": None, "roe_5y_min": None, "industry": None}
    with patch("lib.stock_features.extract_features", return_value=features):
        result = score_fns.generate_synthesis(raw, scores, {"signal_distribution": {"bullish": 0}})
    assert "ROE 最低 0.0%，盈利稳定性不足" in result["risks"]
    assert "所属行业竞争加剧风险" in result["risks"]

    fin["roe_history"] = []
    assert "ROE 18.0%" in score_fns.score_dimensions(raw)["dimensions"]["1_financials"]["label"]
