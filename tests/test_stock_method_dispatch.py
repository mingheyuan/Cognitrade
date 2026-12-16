from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import Mock, call, patch

import pytest

from domain_packs.finance_ashare.subagents import uzi_392_native_methods as methods


def test_screen_only_supplies_a_moat_default_to_the_screen_reader() -> None:
    features = {"moat_known": False, "moat_total": None, "roe_latest": 10}
    engine = Mock()
    engine.extract_features.return_value = features
    engine.run_idea_screen.return_value = {"match": True}
    loader = Mock(return_value=engine)
    with (
        patch.object(methods, "importlib", SimpleNamespace(import_module=loader)),
        patch.object(methods, "build_uzi_raw", return_value={"dimensions": {}}),
    ):
        out = methods.execute_native_method("quantitative_screen", [], ["600000"])
    assert features["moat_total"] is None
    engine.run_idea_screen.assert_called_once_with(
        {**features, "moat_total": 0}, style="quality"
    )
    assert out["results"][0]["result"] == {"match": True}


@pytest.mark.parametrize("method", ["initiation_report", "ic_memo", "model_update"])
def test_nested_valuation_order_and_unavailable_estimates(method: str) -> None:
    engine = Mock()
    engine.extract_features.return_value = {"price": 10}
    engine.compute_dcf.return_value = {"error": "dcf"}
    engine.build_comps_table.return_value = {"peer_count": 1}
    engine.build_initiating_coverage.return_value = {"ready": True}
    engine.build_ic_memo.return_value = {"ready": True}
    engine.build_model_update.return_value = {"ready": True}
    raw = {
        "dimensions": {},
        "similar_stocks": [{"code": "peer", "pe_ttm": 15, "market_cap": 42}],
    }
    with (
        patch.object(
            methods,
            "importlib",
            SimpleNamespace(import_module=Mock(return_value=engine)),
        ),
        patch.object(methods, "build_uzi_raw", return_value=raw),
    ):
        out = methods.execute_native_method(method, [], ["600000"])
    assert engine.mock_calls[:3] == [
        call.extract_features(raw, {}),
        call.compute_dcf({"price": 10}),
        call.build_comps_table(
            {"price": 10},
            [
                {
                    "code": "peer",
                    "pe_ttm": 15,
                    "market_cap": 42,
                    "pe": 15,
                    "market_cap_yi": 42,
                    "ticker": "peer",
                }
            ],
        ),
    ]
    gaps = out["results"][0]["data_gap"]
    assert gaps.index("native_warning:nested_dcf_unavailable") < gaps.index(
        "observation_missing:comps.peer_count"
    )
    assert out["quality_status"] == "degraded"


def test_failure_is_scoped_to_one_symbol() -> None:
    engine = Mock()
    engine.extract_features.return_value = {}
    engine.compute_dcf.side_effect = [ValueError("bad data"), {"value": 6}]
    with (
        patch.object(
            methods,
            "importlib",
            SimpleNamespace(import_module=Mock(return_value=engine)),
        ),
        patch.object(methods, "build_uzi_raw", return_value={"dimensions": {}}),
        patch.object(methods, "record_runtime_failure") as failures,
    ):
        out = methods.execute_native_method("dcf", [], ["600000", "000001"])
    assert failures.call_count == 1
    assert failures.call_args.args[0] == "uzi.native_stock"
    assert out["results"][0]["data_gap"][-1] == "native_exception:ValueError"
    assert out["results"][1]["result"] == {"value": 6}
    assert out["quality_status"] == "degraded"
