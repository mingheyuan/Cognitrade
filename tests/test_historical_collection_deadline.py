"""A slow optional source must not turn acquired historical facts into a gap."""
from datetime import date
from threading import Event
from time import monotonic
from unittest.mock import patch

import pytest

from domain_packs.finance_ashare.tools import snapshot_collector as collector
from domain_packs.finance_ashare.vendor.uzi_3_9_2.source_priority import run_preferred_dimension
from research_system.adapters.vendors import tushare_dimension_router as router
from research_system.adapters.vendors import uzi_request_timeout as budget
from research_system.adapters.vendors.provider_execution import execute_provider_chain
from research_system.adapters.vendors.provider_registry import ProviderSpec


def test_nested_http_scopes_can_shorten_but_cannot_extend_or_remove_parent_deadline(monkeypatch):
    clock = [100.0]
    monkeypatch.setattr(budget, "monotonic", lambda: clock[0])
    with budget.uzi_request_timeout_scope(timeout_seconds=3, total_timeout_seconds=10):
        clock[0] = 104.0
        with budget.uzi_request_timeout_scope(timeout_seconds=20, total_timeout_seconds=150):
            assert budget.remaining_request_budget() == 6
            assert budget._UZI_REQUEST_BUDGET.get()[0] == 3
        with budget.uzi_request_timeout_scope():
            assert budget.remaining_request_budget() == 6
        with budget.uzi_request_timeout_scope(total_timeout_seconds=2):
            assert budget.remaining_request_budget() == 2
        assert budget.remaining_request_budget() == 6
    assert budget.remaining_request_budget() is None


@pytest.mark.parametrize("snapshot_type", ["fundamental", "peers"])
def test_historical_outer_deadline_preserves_preferred_facts_when_legacy_source_hangs(snapshot_type):
    release = Event()
    legacy_started = Event()
    observed_budgets = []
    preferred = {"data": {"roe": "12.5%"}, "_pipeline": {"quality": "partial"},
                 "source": "tushare_proxy", "_source": {"provider_id": "tushare_proxy"}}

    def legacy():
        legacy_started.set()
        release.wait(timeout=3)
        return {"roe": "99%"}

    class Skill:
        def run(self, *, query, symbol, as_of_date):
            # The actual historical route installs a 150s/90s nested request
            # budget. It must inherit the much shorter outer collector limit.
            observed_budgets.append(budget.remaining_request_budget())
            if snapshot_type == "fundamental":
                providers = [ProviderSpec(provider_id=name, source_id=name, vendor_name=name,
                    markets=("cn_equity",), dims=("fundamental",), access="http")
                    for name in ("tushare_proxy", "akshare")]
                execution = execute_provider_chain(providers=providers, merge_preferred=True,
                    loaders={"tushare_proxy": lambda: {"roe": "12.5%"}, "akshare": legacy})
                facts = execution.facts
                assert execution.trace[-1]["error_type"] == "TimeoutError"
            else:
                result = run_preferred_dimension("4_peers", symbol, legacy, as_of_date=as_of_date)
                facts = result["data"]
                assert result["_native_fallback_status"] == "timeout"
            return {"snapshot_type": snapshot_type, "symbol": symbol, "facts": facts}

    started = monotonic()
    try:
        with patch.dict(collector._SYMBOL_SKILLS, {snapshot_type: Skill}), \
             patch.object(collector, "_annotate_point_in_time_snapshot", side_effect=lambda snapshot, **_: snapshot), \
             patch.object(router, "collect_preferred_dimension", return_value=preferred):
            result = collector._run_snapshot_skill_with_deadline(
                query="historical deadline regression", symbol="002371.SZ", snapshot_type=snapshot_type,
                provider_registry=None, dependencies=None, timeout_seconds=0.7, as_of_date=date(2026, 9, 24),
            )
        assert legacy_started.is_set(), "the old fallback must still be attempted"
        assert result["facts"]["roe"] == "12.5%"
        assert 0 < observed_budgets[0] < 0.7
        assert monotonic() - started < 1.5
    finally:
        release.set()
