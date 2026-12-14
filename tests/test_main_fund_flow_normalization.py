from copy import deepcopy
from datetime import date
from importlib import import_module

import pandas as pd
import pytest

from research_system.adapters.vendors.main_fund_flow import (
    AMOUNT, GROUP, normalize_main_fund_flow,
)
from domain_packs.finance_ashare.skills.capital_flow_snapshot.skill import CapitalFlowSnapshotSkill
from domain_packs.finance_ashare.vendor.uzi_3_9_2.runtime import Uzi392FetcherRuntime
from domain_packs.finance_ashare.vendor.uzi_3_9_2.source_priority import _merge_native_missing
from research_system.adapters.vendors.provider_execution import _merge_preferred_fields
from research_system.adapters.vendors.provider_registry import VendorProviderRegistry
from research_system.runtime.platform.settings import Settings


def rows(column="主力净流入"):
    return [{"date": f"2026-09-{day:02}", column: day * 100_000_000} for day in range(1, 26)]


@pytest.mark.parametrize("column", [AMOUNT, "主力净流入", "main_net_inflow"])
@pytest.mark.parametrize("reverse", [False, True])
def test_dates_aliases_cutoff_and_no_mutation(column, reverse):
    sequence = rows(column)[:: -1] if reverse else rows(column)
    sequence += [sequence[10].copy(), {"date": "bad", column: 1}]
    original = {"recent_flows": sequence, "main_5d": "wrong", "margin_recent": [123]}
    saved = deepcopy(original)
    actual = normalize_main_fund_flow(original, as_of_date=date(2026, 9, 24))
    assert actual["main_flow_coverage"]["latest_5_dates"] == [f"2026-09-{d}" for d in (24, 23, 22, 21, 20)]
    assert len(actual["main_fund_flow_20d"]) == 20
    assert actual["main_fund_flow_20d"][-1]["date"] == "2026-09-05"
    assert actual["main_5d"] == "+110.00亿"
    assert actual["main_20d"] == "+290.00亿"
    assert actual["latest_flow"][column] == 24e8
    assert actual["margin_recent"] == [123]
    assert original == saved
    assert normalize_main_fund_flow(actual, as_of_date=date(2026, 9, 24)) == actual


def test_zero_invalid_values_and_total_flow_are_not_confused():
    actual = normalize_main_fund_flow({"recent_flows": [
        {"date": "20260924", AMOUNT: 0, "主力净流入": 99},
        {"date": "20260923", AMOUNT: None, "主力净流入": "—", "main_net_inflow": "-1,234.5"},
        {"date": "20260922", AMOUNT: float("nan"), "主力净流入": 2},
        {"date": "20260921", "net_mf_amount": 123},
        {"date": "20260920", AMOUNT: float("inf")},
        {"date": "20260919", AMOUNT: True},
        {"date": "20260918", AMOUNT: 10, "amount_unit": "万元"},
    ]})
    assert [r[AMOUNT] for r in actual["recent_flows"]] == [0, -1234.5, 2]
    assert actual["main_5d"] == "—"
    assert actual["main_flow_coverage"]["five_day_complete"] is False
    missing = normalize_main_fund_flow({"recent_flows": [{"date": "20260924", "net_mf_amount": 123}], "main_5d": "+1亿"})
    assert missing["main_fund_flow_20d"] == []
    assert missing["main_5d"] == "—"
    assert missing["main_flow_coverage"]["status"] == "no_valid_observations"


def test_native_feature_score_and_chart_consume_same_latest_five(tmp_path):
    Uzi392FetcherRuntime(workspace_root=tmp_path)
    data = normalize_main_fund_flow({"main_fund_flow_20d": rows()}, as_of_date="2026-09-24")
    raw = {"ticker": "002371.SZ", "dimensions": {"12_capital_flow": {"data": data}}}
    features = import_module("lib.stock_features").extract_features(raw, {})
    score = import_module("lib.pipeline.score_fns").score_dimensions(raw)
    chart = import_module("lib.report.dim_viz")._viz_capital_flow(data)
    assert features["main_fund_5d_net_yi"] == 110
    assert "+110.0亿" in score["dimensions"]["12_capital_flow"]["label"]
    assert "+110.00亿" in chart


@pytest.mark.parametrize("as_of", [None, date(2026, 9, 24)])
@pytest.mark.parametrize("available", ["tushare_proxy_capital_flow", "tushare_capital_flow", "akshare_capital_flow", "efinance_capital_flow"])
def test_source_failover_normal_and_historical(tmp_path, as_of, available):
    settings = Settings.from_env(tmp_path).model_copy(update={
        "tushare_proxy_token": "test", "tushare_token": "test", "tushare_proxy_url": "https://proxy.example.test",
        "provider_policy_overrides": {"capital_flow": "akshare_capital_flow,efinance_capital_flow"},
    })
    skill = CapitalFlowSnapshotSkill(VendorProviderRegistry(settings))
    names = ["tushare_proxy_capital_flow", "tushare_capital_flow", "akshare_capital_flow", "efinance_capital_flow"]
    calls = []
    class Adapter:
        def __init__(self, name): self.name = name
        def get_capital_flow_snapshot(self, **kwargs):
            calls.append(self.name)
            if names.index(self.name) < names.index(available):
                raise ConnectionError("test failure")
            key = AMOUNT if self.name.startswith("akshare") else "主力净流入"
            return {"recent_flows": rows(key)}
    skill.adapters = {name: Adapter(name) for name in names}
    result = skill.run(query="资金流", symbol="002371.SZ", as_of_date=as_of)
    facts = result["facts"]
    assert result["field_sources"]["main_fund_flow_20d"] == available
    assert result["field_sources"]["main_5d"] == available
    assert calls[:names.index(available)+1] == names[:names.index(available)+1]
    assert facts["main_fund_flow_20d"][0]["date"] == ("2026-09-24" if as_of else "2026-09-25")
    assert facts["main_5d"] == ("+110.00亿" if as_of else "+115.00亿")


def test_lower_source_cannot_mix_series_or_summaries():
    first = normalize_main_fund_flow({"recent_flows": rows()})
    second = normalize_main_fund_flow({"recent_flows": [{"date": "2026-09-25", AMOUNT: -999}]})
    sources = {key: "proxy" for key in GROUP}
    merged = _merge_preferred_fields(first, second, "official", sources)
    for key in GROUP:
        assert merged[key] == first[key]
        assert sources[key] == "proxy"
    result = _merge_native_missing({"data": first, "source": "proxy"}, {"data": second, "source": "native"})
    for key in GROUP:
        assert result["data"][key] == first[key]
    missing = normalize_main_fund_flow({"recent_flows": []})
    recovered = _merge_preferred_fields(missing, second, "official", {})
    assert recovered["main_fund_flow_20d"] == second["main_fund_flow_20d"]


def test_akshare_receives_bare_stock_code(monkeypatch):
    from research_system.adapters.vendors import akshare_capital_flow_adapter as adapter
    calls = []
    def get(**kwargs):
        calls.append(kwargs)
        return pd.DataFrame([{"日期": "2026-09-24", AMOUNT: 123}])
    monkeypatch.setattr(adapter.ak, "stock_individual_fund_flow", get)
    result = adapter.AkShareCapitalFlowAdapter().get_capital_flow_snapshot(symbol="002371.SZ", as_of_date=date(2026, 9, 24))
    assert calls == [{"stock": "002371", "market": "sz"}]
    assert result["recent_flows"][0][AMOUNT] == 123


def test_host_features_use_exact_cny_not_magnitude_guess():
    from domain_packs.finance_ashare.subagents.uzi_methodology import build_features
    result = build_features([{"symbol": "002371.SZ", "snapshot_type": "capital_flow", "snapshot_date": "2026-09-24",
        "facts": {"recent_flows": [{"date": "2026-09-24", "主力净流入": 100}]}}], "002371.SZ")
    assert result["main_fund_5d_net_yi"] == pytest.approx(0.000001)
