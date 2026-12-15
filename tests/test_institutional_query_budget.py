from datetime import date
from unittest.mock import patch

import pytest
import requests

from research_system.adapters.vendors import institutional_query_budget as budget
from research_system.adapters.tushare import session
from research_system.adapters.vendors import tushare_dimension_router as router
from research_system.adapters.vendors import uzi_request_timeout as outer
from research_system.adapters.vendors.provider_execution import execute_provider_chain
from research_system.adapters.vendors.provider_registry import ProviderSpec
from research_system.adapters.tushare.capital_enrichment import enrich_capital_flow
from research_system.adapters.tushare.capital_flow import TuShareCapitalFlowAdapter

CODE = "002371.SZ"


class Client:
    timeout = 15.0

    def __init__(self, response):
        self.response = response
        self.calls = []

    def set_timeout(self, value):
        self.timeout = value

    def query(self, api, **params):
        import pandas as pd
        self.calls.append((api, params, self.timeout))
        return pd.DataFrame(self.response(api, params))


@pytest.fixture
def clock(monkeypatch):
    now = [100.0]
    for module in (session, budget, outer):
        monkeypatch.setattr(module, "monotonic", lambda: now[0])
    return now


def test_reserved_phase_survives_expired_core_budget_and_restores_request_timeout(clock):
    client = Client(lambda *_: [])
    q = router.DimensionQueries(client, date(2026, 9, 24))
    clock[0] = 121.9
    q.rows("core")
    assert client.calls[-1][2] == pytest.approx(0.1)
    clock[0] = 123
    with budget.institutional_query_budget(q) as meta:
        rows, info = budget.read_fund_period(q, CODE, "20260630")
        assert q.deadline == 168
    assert meta["effective_seconds"] == 45
    assert client.calls[-1][2] == 15
    assert info["status"] == "query_success_empty"
    assert q.deadline == 122


def test_reservation_never_extends_outer_deadline_and_reserves_return_time(clock):
    q = router.DimensionQueries(Client(lambda *_: []), date(2026, 9, 24))
    with outer.uzi_request_timeout_scope(total_timeout_seconds=4):
        with budget.institutional_query_budget(q) as meta:
            assert q.deadline == 103
            assert meta["effective_seconds"] == 3
        clock[0] = 104
        with budget.institutional_query_budget(q):
            _, info = budget.read_fund_period(q, CODE, "20260630")
            assert info["status"] == "budget_exhausted"
            assert info["requests_sent"] == 0


@pytest.mark.parametrize("error", [requests.ReadTimeout("secret-url"), PermissionError("permission denied"), ConnectionError("secret-url")])
def test_interface_failures_are_not_empty_data_or_budget_exhaustion(error, clock):
    def fail(*_):
        raise error
    q = router.DimensionQueries(Client(fail), date(2026, 9, 24))
    with budget.institutional_query_budget(q):
        _, info = budget.read_fund_period(q, CODE, "20260630")
    assert info["status"] == "interface_failed"
    assert info["requests_sent"] == 1
    assert info["pagination_complete"] is False
    assert "secret" not in str(info)


def test_partial_paginated_quarter_is_discarded_and_later_queries_not_sent(clock):
    def response(api, params):
        if params["offset"] == 0:
            return [{"row": i} for i in range(1000)]
        clock[0] = 146
        raise requests.ReadTimeout("secret-url")
    q = router.DimensionQueries(Client(response), date(2026, 9, 24))
    with budget.institutional_query_budget(q):
        rows, first = budget.read_fund_period(q, CODE, "20260630")
        _, second = budget.read_fund_period(q, CODE, "20260331")
    assert rows == []
    assert first["status"] == second["status"] == "budget_exhausted"
    assert first["requests_sent"] == 2
    assert first["pages_received"] == 1
    assert first["discarded_partial_count"] == 1000
    assert second["requests_sent"] == 0


def test_empty_response_and_no_visible_disclosure_have_distinct_states():
    def response(api, params):
        if api != "fund_portfolio":
            return []
        if params["period"] == "20260630":
            return [{"symbol": CODE, "ts_code": "A.OF", "end_date": "20260630",
                     "ann_date": "20260925", "stk_float_ratio": 1}]
        if params["period"] == "20260331":
            return [{"symbol": CODE, "ts_code": "A.OF", "end_date": "20260331",
                     "ann_date": "20260420", "stk_float_ratio": 0}]
        return []
    q = router.DimensionQueries(Client(response), date(2026, 9, 24))
    result = enrich_capital_flow(q, CODE, {})
    queries = result["capital_flow_coverage"]["institutional_history"]["period_queries"]
    assert [r["status"] for r in queries[:3]] == ["no_cutoff_visible_data", "observed", "query_success_empty"]
    assert result["institutional_history"]["fund"] == [0]
    assert result["institutional_history"]["quarters"] == ["26Q1"]


def test_failed_source_diagnostics_remain_in_trace_without_erasing_selected_history():
    def facts(value, status):
        result = {"capital_flow_coverage": {"institutional_history": {"policy": budget.POLICY,
            "period_queries": [{"status": status}]}}, "main_20d": "1"}
        if value:
            result["institutional_history"] = {"fund": [value], "quarters": ["26Q2"]}
        return result
    providers = [ProviderSpec(provider_id=k, source_id=k, vendor_name=k,
        markets=("cn_equity",), dims=("capital_flow",), access="sdk") for k in ("tushare_proxy", "tushare")]
    selected = facts(1, "observed")
    failed = facts(None, "interface_failed")
    failed["availability"] = "no_data"
    result = execute_provider_chain(providers=providers, merge_preferred=True,
        loaders={"tushare_proxy": lambda: selected, "tushare": lambda: failed})
    assert result.facts["institutional_history"] == selected["institutional_history"]
    assert result.facts["capital_flow_coverage"]["institutional_history"]["period_queries"][0]["status"] == "observed"
    assert result.trace[-1]["institutional_history_coverage"]["period_queries"][0]["status"] == "interface_failed"
    assert result.trace[-1]["status"] == "no_data"


def test_successful_fallback_replaces_the_whole_failed_observation():
    primary = {"capital_flow_coverage": {"institutional_history": {"policy": budget.POLICY, "status": "failed"}},
               "institutional_fund_holdings": [{"partial": True}]}
    lower = {"institutional_history": {"fund": [2]}, "institutional_fund_holdings": [{"complete": True}],
             "capital_flow_coverage": {"institutional_history": {"policy": budget.POLICY, "status": "observed"}}}
    result = router.merge_dimension_fields(primary, lower)
    assert result == lower
    # Unsupported native zero arrays must not augment a fund-only series.
    assert router.merge_dimension_fields(result, {"institutional_history": {"qfii": [0]}}) == lower


@pytest.mark.parametrize("as_of", [None, date(2026, 9, 24)])
def test_normal_and_historical_adapter_retain_empty_query_diagnostics(as_of):
    with patch("research_system.adapters.tushare.capital_flow.create_tushare_client",
               return_value=Client(lambda *_: [])):
        facts = TuShareCapitalFlowAdapter("dummy", source_id="tushare_proxy").get_capital_flow_snapshot(
            symbol=CODE, as_of_date=as_of)
    assert facts["availability"] == "no_data"
    coverage = facts["capital_flow_coverage"]["institutional_history"]
    assert coverage["reserved_seconds"] == 45
    assert len(coverage["period_queries"]) == 8
    assert {r["status"] for r in coverage["period_queries"]} == {"query_success_empty"}
