from datetime import date
from types import SimpleNamespace

import pandas as pd
import pytest

from research_system.adapters.vendors import tushare_global_financials as module
from research_system.adapters.vendors.uzi_global_peer_adapter import YahooGlobalPeerProvider


SETTINGS = SimpleNamespace(tushare_proxy_token="fixture-p", tushare_proxy_url="https://proxy.example",
                           tushare_token="fixture-o", tushare_request_timeout_seconds=2)


def client_factory(monkeypatch, responses, calls):
    def factory(*args, source_id, **kwargs):
        def query(api, **params):
            calls.append((source_id, api, params))
            rows = responses.get((source_id, api), [])
            if isinstance(rows, Exception):
                raise rows
            return pd.DataFrame(rows)
        return SimpleNamespace(query=query)
    monkeypatch.setattr(module, "create_tushare_client", factory)


def us_row(**changes):
    return {"ts_code": "AAPL", "end_date": "20251231", "financial_date": "20251227", "ind_type": "Q4",
            "notice_date": "20260201", "currency_abbr": "USD", "operate_income": 100, **changes}


def test_each_annual_field_uses_proxy_then_official_then_yahoo(monkeypatch):
    calls = []
    client_factory(monkeypatch, {("tushare_proxy", "us_fina_indicator"): [us_row()],
        ("tushare", "us_fina_indicator"): [us_row(operate_income=999, gross_profit=40)]}, calls)
    yahoo = {"symbol": "AAPL", "currency": "USD", "source": "yahoo_fundamentals_timeseries", "periods": {
        "2025-12-27": {"revenue": 1000, "gross_profit": 400, "net_income": 10, "gross_margin": 40, "net_margin": 1}}}
    monkeypatch.setattr(YahooGlobalPeerProvider, "_yahoo_financials", lambda *a: yahoo)
    data = YahooGlobalPeerProvider(settings=SETTINGS).financials("AAPL")
    fields = data["periods"]["2025-12-27"]
    assert fields["revenue"] == 100 and fields["gross_profit"] == 40 and fields["net_income"] == 10
    assert fields["net_margin"] == 10
    assert [provider for provider, *_ in calls] == ["tushare_proxy", "tushare"]
    sources = data["field_provenance"]
    assert sources["periods.2025-12-27.revenue"]["provider"] == "tushare_proxy"
    assert sources["periods.2025-12-27.gross_profit"]["provider"] == "tushare"
    assert sources["periods.2025-12-27.net_income"]["provider"] == "yahoo"
    assert yahoo["periods"]["2025-12-27"]["net_margin"] == 1


def test_yahoo_failure_keeps_acquired_tushare_data(monkeypatch):
    client_factory(monkeypatch, {("tushare_proxy", "us_fina_indicator"): [us_row()]}, [])
    def fail(*args):
        raise TimeoutError("private response")
    monkeypatch.setattr(YahooGlobalPeerProvider, "_yahoo_financials", fail)
    provider = YahooGlobalPeerProvider(settings=SETTINGS)
    assert provider.financials("AAPL")["periods"]["2025-12-27"]["revenue"] == 100
    assert "private response" not in repr(provider.source_trace)


def test_foreign_period_and_publication_filter_and_no_parent_profit_alias(monkeypatch):
    client_factory(monkeypatch, {("tushare_proxy", "us_fina_indicator"): [us_row(parent_holder_netprofit=20),
        us_row(operate_income=999, notice_date="20261001"), us_row(ts_code="MSFT", operate_income=888)]}, [])
    result = module.collect_preferred_global_financials("AAPL", settings=SETTINGS, as_of_date=date(2026, 9, 24))
    assert result["periods"] == {"2025-12-27": {"revenue": 100}}
    assert "net_income" not in result["periods"]["2025-12-27"]


def test_historical_yahoo_is_not_queried_to_fill_publication_gaps(monkeypatch):
    client_factory(monkeypatch, {}, [])
    monkeypatch.setattr(YahooGlobalPeerProvider, "_yahoo_financials", lambda *a: pytest.fail("current-only Yahoo queried"))
    result = YahooGlobalPeerProvider(settings=SETTINGS, as_of_date=date(2026, 9, 24)).financials("0700.HK")
    assert not result.get("periods")
    assert result["source_trace"][-1]["status"] == "not_queried"


def test_currency_mismatch_cannot_mix_periods_or_values():
    a = {"currency": "USD", "periods": {"2025-12-31": {"revenue": 0}}}
    b = {"currency": "HKD", "periods": {"2025-12-31": {"revenue": 1, "net_income": 9}}}
    assert module.merge_annual_facts(a, b, provider="other") == a


def test_a_share_target_uses_disclosed_annual_statements(monkeypatch):
    responses = {}
    for api, fields in (("income", {"revenue": 100, "n_income": -10}),
                        ("balancesheet", {"total_hldr_eqy_exc_min_int": 50}),
                        ("cashflow", {"n_cashflow_act": 20, "c_pay_acq_const_fiolta": 5})):
        responses["tushare_proxy", api] = [{"ts_code": "600519.SH", "end_date": "20251231",
                                          "ann_date": "20260401", "report_type": "1", **fields}]
    client_factory(monkeypatch, responses, [])
    result = module.collect_preferred_global_financials("600519.SS", settings=SETTINGS, as_of_date=date(2026, 9, 24))
    row = result["periods"]["2025-12-31"]
    assert result["currency"] == "CNY"
    assert row["net_margin"] == -10 and row["roe"] == -20 and row["free_cash_flow"] == 15


def test_other_global_markets_keep_original_source_without_wrong_api(monkeypatch):
    calls = []
    client_factory(monkeypatch, {}, calls)
    assert module.collect_preferred_global_financials("7203.T", settings=SETTINGS) == {}
    assert calls == []
