from copy import deepcopy
from datetime import date, timedelta
from time import monotonic

import pytest

from research_system.adapters.vendors.tushare_foreign_equity_adapter import (
    classify_foreign_ticker, collect_foreign_dimension,
)


class Queries:
    def __init__(self, responses=None, cutoff=None):
        self.target = date(2026, 9, 24)
        self.cutoff_at = cutoff
        self.responses = responses or {}
        self.calls, self.errors = [], []
        self.deadline = monotonic() + 30

    def rows(self, api, **params):
        self.calls.append((api, params))
        value = self.responses.get(api, [])
        if isinstance(value, Exception):
            raise value
        return deepcopy(value(params) if callable(value) else value)


def collect(dimension, responses, market="US", historical=True, cutoff=None):
    q = Queries(responses, cutoff)
    return collect_foreign_dimension(dimension, q, "NVDA" if market == "US" else "00700.HK", market, historical), q


def indicator(**overrides):
    return {"ts_code": "NVDA", "end_date": "20260125", "notice_date": "20260225", "ind_type": "Q4",
            "std_report_date": "20251231", "currency": "美元", "operate_income": 100e8,
            "parent_holder_netprofit": 20e8, "operate_income_yoy": 10, "parent_holder_netprofit_yoy": -5,
            "roe_avg": 12.5, "net_profit_ratio": 20, "gross_profit_ratio": 60, "current_ratio": 2.5,
            "debt_asset_ratio": 30, "basic_eps": 1.25, **overrides}


def bar(code="NVDA", day="20260923", **overrides):
    return {"ts_code": code, "trade_date": day, "open": 100, "high": 103, "low": 99, "close": 102,
            "vol": 12345, "amount": 1259190, "pre_close": 100, "pct_change": 2, **overrides}


@pytest.mark.parametrize("symbol,expected", [
    ("HK700", ("HK", "00700.HK")), ("700.HK", ("HK", "00700.HK")),
    ("SEHK.00700", ("HK", "00700.HK")), ("00700", ("HK", "00700.HK")),
    ("nvda", ("US", "NVDA")), ("BRK.B", ("US", "BRK.B")), ("NVDA.US", ("US", "NVDA")),
    ("002371", None), ("600519.SH", None), ("SAP.DE", None), ("7203.T", None), ("", None),
])
def test_market_classification_is_explicit(symbol, expected):
    assert classify_foreign_ticker(symbol) == expected


def test_unknown_market_or_dimension_never_calls_ashare_api():
    q = Queries()
    assert collect_foreign_dimension("1_financials", q, "600519.SH", "US", True) == {}
    assert collect_foreign_dimension("3_macro", q, "NVDA", "US", True) == {}
    assert not q.calls


def test_all_failures_do_not_make_currency_only_success():
    result, q = collect("0_basic", {"us_basic": PermissionError(), "us_daily": TimeoutError(), "us_fina_indicator": PermissionError()}, historical=False)
    assert result == {}
    assert len(q.errors) == 3
    assert {api for api, _ in q.calls} == {"us_basic", "us_daily", "us_fina_indicator"}


def test_basic_retains_independent_quotes_and_does_not_invent_market_cap_units():
    result, q = collect("0_basic", {"us_basic": TimeoutError(), "us_daily": [bar(pe=20, pb=4, total_mv=123)],
                                    "us_fina_indicator": [indicator()]})
    assert result["price"] == 102
    assert result["eps"] == 1.25
    assert result["currency"] == result["eps_currency"] == "USD"
    assert result["quote_raw"]["total_mv"] == 123
    assert "market_cap_raw" not in result and "pe_ttm" not in result
    assert result["pe"] == 20
    assert result["_field_provenance"]["eps"]["source_interface"] == "us_fina_indicator"
    assert {api.split("_")[0] for api, _ in q.calls} == {"us"}


def test_historical_current_name_cannot_claim_asof_identity():
    result, _ = collect("0_basic", {"us_basic": [{"ts_code": "NVDA", "name": "Today's renamed company", "list_date": "19990122"}]})
    assert result["listed_date"] == "1999-01-22"
    assert "name" not in result
    future, _ = collect("0_basic", {"us_basic": [{"ts_code": "NVDA", "name": "Future IPO", "list_date": "20270924"}]}, historical=False)
    assert future == {}


def test_us_cutoff_excludes_same_china_day_future_new_york_close():
    result, _ = collect("0_basic", {"us_daily": [bar(day="20260923", close=100), bar(day="20260924", close=999)]})
    assert result["price"] == 100
    assert result["observed_at"] == "2026-09-23T16:00:00-04:00"
    before, _ = collect("0_basic", {"us_daily": [bar(day="20260923")]}, cutoff="2026-09-24T03:59:59+08:00")
    assert before == {}
    at_close, _ = collect("0_basic", {"us_daily": [bar(day="20260923")]}, cutoff="2026-09-24T04:00:00+08:00")
    assert at_close["price"] == 102


def test_us_winter_close_uses_dst_not_fixed_china_hour():
    q = Queries({"us_daily": [bar(day="20260122")]}, "2026-01-23T04:30:00+08:00")
    q.target = date(2026, 1, 23)
    assert collect_foreign_dimension("0_basic", q, "NVDA", "US", True) == {}
    q.cutoff_at = "2026-01-23T05:00:00+08:00"
    assert collect_foreign_dimension("0_basic", q, "NVDA", "US", True)["price"] == 102


def test_hk_quote_requires_documented_publish_time_and_keeps_crossing_ohlc():
    source = {"hk_daily": [bar("00700.HK", "20260924", open=105, high=103, close=106)]}
    result, _ = collect("2_kline", source, "HK", cutoff="2026-09-24T18:00:00+08:00")
    assert result["ohlcv"][0]["close"] == 106
    assert result["ohlcv_adjustment"] == "unadjusted"
    before, _ = collect("2_kline", source, "HK", cutoff="2026-09-24T17:59:00+08:00")
    assert before == {}


def test_us_financials_use_notice_date_percentage_points_and_actual_fiscal_year():
    source = {"us_fina_indicator": [indicator(), indicator(end_date="20260725", notice_date="20260925", operate_income=999e8),
                                  indicator(end_date="20250427", notice_date=None)]}
    result, q = collect("1_financials", source)
    assert result["roe"] == "12.5%" and result["net_margin"] == "20.0%"
    assert result["revenue_history"] == [100.0] and result["net_profit_history"] == [20.0]
    assert result["financial_years"] == ["2025"]
    assert result["financial_health"]["current_ratio"] == 2.5
    assert result["revenue_growth"] == "+10.0%" and result["profit_growth"] == "-5.0%"
    assert result["currency"] == "USD"
    assert len(result["financial_indicator_raw"]) == 1
    assert any(error["error_type"] == "PublicationEvidenceMissing" for error in q.errors)
    assert [api for api, _ in q.calls] == ["us_fina_indicator"]


def test_date_only_disclosure_conservatively_waits_local_day_end():
    source = {"us_fina_indicator": [indicator(notice_date="20260923")]}
    before, _ = collect("1_financials", source, cutoff="2026-09-24T08:00:00+08:00")
    assert before == {}
    after, _ = collect("1_financials", source, cutoff="2026-09-24T12:00:00+08:00")
    assert after["roe"] == "12.5%"
    exact, _ = collect("1_financials", {"us_fina_indicator": [indicator(notice_date="2026-09-23T17:00:00-04:00")]}, cutoff="2026-09-24T05:00:00+08:00")
    assert exact["roe"] == "12.5%"


def test_hk_historical_report_end_is_not_announcement_evidence():
    row = indicator(ts_code="00700.HK", notice_date=None, ind_type="Y", currency="HKD", holder_profit=10e8)
    source = {"hk_fina_indicator": [row], "hk_income": [{"ts_code": "00700.HK", "end_date": "20251231", "ind_name": "Revenue", "ind_value": 100}]}
    historical, q = collect("1_financials", source, "HK", historical=True)
    assert historical == {}
    assert q.errors == [{"api": "hk_fina_indicator", "error_type": "PublicationEvidenceMissing"}]
    assert [api for api, _ in q.calls] == ["hk_fina_indicator"]
    current, q = collect("1_financials", source, "HK", historical=False)
    assert current["net_profit_history"] == [10.0]
    assert current["financial_publication_basis"] == "current_snapshot"
    assert current["income_raw"][0]["ind_value"] == 100
    assert {api for api, _ in q.calls} == {"hk_fina_indicator", "hk_income", "hk_balancesheet", "hk_cashflow"}


def test_current_statement_permission_failure_does_not_discard_other_statements():
    source = {"us_fina_indicator": TimeoutError(), "us_income": [{"ts_code": "NVDA", "end_date": "20260125", "ind_name": "Revenue", "ind_value": 123}],
              "us_balancesheet": PermissionError(), "us_cashflow": [{"ts_code": "NVDA", "end_date": "20260125", "ind_name": "Operating cash", "ind_value": 50}]}
    result, q = collect("1_financials", source, historical=False)
    assert result["income_raw"][0]["ind_value"] == 123
    assert result["cashflow_raw"][0]["ind_value"] == 50
    assert "roe" not in result and "financial_health" not in result
    assert len(q.errors) == 2


def test_currency_switch_does_not_mix_annual_history_units():
    source = {"us_fina_indicator": [indicator(end_date="20250125", currency="人民币", operate_income=700e8), indicator()]}
    result, _ = collect("1_financials", source)
    assert result["revenue_history"] == [100]
    assert result["financial_years"] == ["2025"]


def test_zero_ratios_are_real_values_not_missing():
    result, _ = collect("1_financials", {"us_fina_indicator": [indicator(roe_avg=0, net_profit_ratio=0, basic_eps=0)]})
    assert result["roe"] == result["net_margin"] == "0.0%"
    assert result["eps"] == 0


def test_kline_runs_real_native_projection_and_skips_invalid_or_foreign_rows():
    rows = [bar(day=(date(2026, 9, 1) + timedelta(days=i)).strftime("%Y%m%d"), close=100 + i) for i in range(20)]
    rows += [bar(day="20260921", close=None), bar(day="20260922", vol=float("nan")), bar(code="AAPL", close=999), bar(day="20260924", close=999)]
    result, q = collect("2_kline", {"us_daily": rows})
    assert result["kline_record_count"] == 20
    assert result["ma5"] == 117
    assert result["ohlcv_adjustment"] == "unadjusted"
    assert result["_field_provenance"]["ma5"]["origin"] == "derived"
    assert result["_field_provenance"]["ohlcv"]["origin"] == "direct"
    assert all(api == "us_daily" for api, _ in q.calls)


def test_us_valuation_uses_reported_pe_not_ttm_and_derives_percentile():
    rows = [bar(day="20260921", pe=10, pb=1), bar(day="20260922", pe=20, pb=2), bar(day="20260923", pe=30, pb=3)]
    result, _ = collect("10_valuation", {"us_daily": rows})
    assert result["pe"] == 30 and result["pe_quantile"] == pytest.approx(200 / 3)
    assert result["pe_history"] == [10, 20, 30]
    assert result["pe_basis"] == "reported_pe_unspecified" and "pe_ttm" not in result


def test_hk_valuation_has_distinct_financial_snapshot_basis():
    row = indicator(ts_code="00700.HK", notice_date=None, currency="HKD", pe_ttm=18, pb_ttm=3)
    current, _ = collect("10_valuation", {"hk_fina_indicator": [row]}, "HK", historical=False)
    assert current["pe_ttm"] == 18 and current["pb"] == 3
    assert current["pe_basis"] == "TTM_financial_indicator_snapshot"
    historical, _ = collect("10_valuation", {"hk_fina_indicator": [row]}, "HK", historical=True)
    assert historical == {}


def test_exhausted_budget_does_not_call_vendor():
    q = Queries()
    q.deadline = monotonic() - 1
    assert collect_foreign_dimension("1_financials", q, "NVDA", "US", False) == {}
    assert not q.calls
    assert all(error["error_type"] == "TimeoutError" for error in q.errors)


def test_invalid_explicit_cutoff_fails_closed():
    with pytest.raises(ValueError, match="invalid_foreign_publication_cutoff"):
        collect("2_kline", {"us_daily": [bar()]}, cutoff="bad cutoff")


def configured(tmp_path):
    from research_system.runtime.platform.settings import Settings
    return Settings.from_env(tmp_path).model_copy(update={
        "tushare_proxy_token": "test-proxy", "tushare_token": "test-official",
        "tushare_proxy_url": "https://proxy.example.test", "mx_api_key": "", "provider_policy_overrides": {},
    })


def fake_clients(monkeypatch, responses, calls):
    class Frame:
        def __init__(self, rows): self.rows, self.empty = rows, not rows
        def to_dict(self, *_): return deepcopy(self.rows)

    class Client:
        def __init__(self, source): self.source = source
        def query(self, api, **params):
            calls.append((self.source, api, params))
            value = responses.get(self.source, {}).get(api, [])
            if isinstance(value, Exception):
                raise value
            return Frame(value)

    monkeypatch.setattr("research_system.adapters.vendors.tushare_client.create_tushare_client", lambda *_, **kw: Client(kw["source_id"]))
    monkeypatch.setattr("research_system.adapters.vendors.provider_registry.find_spec", lambda _: object())


@pytest.mark.parametrize("market", ["hk_equity", "us_equity"])
@pytest.mark.parametrize("dimension", ["market", "fundamental"])
def test_foreign_registry_has_both_endpoint_priorities(tmp_path, monkeypatch, market, dimension):
    from research_system.adapters.vendors.provider_registry import VendorProviderRegistry
    monkeypatch.setattr("research_system.adapters.vendors.provider_registry.find_spec", lambda _: object())
    chain = VendorProviderRegistry(configured(tmp_path)).get_provider_chain(dimension, market)
    assert [provider.source_id for provider in chain[:2]] == ["tushare_proxy", "tushare"]
    assert all(provider.source_id not in {"tushare_proxy", "tushare"} for provider in chain[2:])


def test_market_skill_calls_both_foreign_endpoints_then_legacy_and_keeps_bars(tmp_path, monkeypatch):
    from domain_packs.finance_ashare.skills.market_snapshot.skill import MarketSnapshotSkill
    from research_system.adapters.vendors.provider_registry import VendorProviderRegistry
    calls = []
    fake_clients(monkeypatch, {
        "tushare_proxy": {"us_daily": [bar()], "us_basic": TimeoutError()},
        "tushare": {"us_daily": [bar(close=999)], "us_fina_indicator": [indicator()]},
    }, calls)
    skill = MarketSnapshotSkill(VendorProviderRegistry(configured(tmp_path)))
    class Legacy:
        def get_market_snapshot(self, **_):
            calls.append(("legacy", "daily", {}))
            return {"bars": [{"date": "2026-09-23", "close": 888}], "latest_bar": {"close": 888}}
        def get_market_overview(self, **_): return {"security_name": "Legacy Name", "latest_price": 888}
    skill.adapters = {"direct_http_market": Legacy()}
    result = skill.run(query="historical quote", symbol="NVDA", as_of_date=date(2026, 9, 24))
    assert result["facts"]["market_hist"]["bars"][0]["close"] == 102
    assert result["facts"]["market_overview"]["latest_price"] == 102
    assert result["facts"]["market_overview"]["eps"] == 1.25
    assert result["facts"]["market_overview"]["security_name"] == "Legacy Name"
    assert result["field_sources"]["market_hist.bars"]["provider"] == "tushare_proxy_market"
    assert result["field_sources"]["market_overview.eps"]["provider"] == "tushare_market"
    sources = [source for source, _, _ in calls]
    assert max(i for i, source in enumerate(sources) if source == "tushare_proxy") < sources.index("tushare") < sources.index("legacy")
    assert [api for source, api, _ in calls if source == "tushare_proxy"].count("us_daily") == 1
    assert all(api.startswith("us_") for source, api, _ in calls if source != "legacy")
    assert len(result["source_trace"]) == 3


def test_fundamental_skill_preserves_reporting_currency_and_fills_only_missing_fields(tmp_path, monkeypatch):
    from domain_packs.finance_ashare.skills.fundamental_snapshot.skill import FundamentalSnapshotSkill
    from research_system.adapters.vendors.provider_registry import VendorProviderRegistry
    calls = []
    fake_clients(monkeypatch, {
        "tushare_proxy": {"us_fina_indicator": [indicator(currency="人民币", current_ratio=None)]},
        "tushare": {"us_fina_indicator": [indicator(currency="人民币", roe_avg=999)]},
    }, calls)
    skill = FundamentalSnapshotSkill(VendorProviderRegistry(configured(tmp_path)))
    class Legacy:
        def get_fundamental_snapshot(self, **_):
            calls.append(("legacy", "financial", {}))
            return {"financial_data": {"roe": "888%", "dividend_yield": "2%"}}
    skill.adapters = {"yfinance_fundamental": Legacy()}
    result = skill.run(query="historical financial", symbol="NVDA", as_of_date=date(2026, 9, 24))
    native = result["facts"]["financial_data"]
    assert native["roe"] == "12.5%"
    assert native["financial_health"]["current_ratio"] == 2.5
    assert native["dividend_yield"] == "2%"
    assert result["facts"]["currency"] == native["currency"] == "CNY"
    assert result["field_sources"]["financial_data.roe"]["provider"] == "tushare_proxy_fundamental"
    assert result["field_sources"]["financial_data.financial_health.current_ratio"]["provider"] == "tushare_fundamental"
    assert [row["source_id"] for row in result["source_trace"]] == ["tushare_proxy", "tushare", "yfinance"]
    assert [source for source, _, _ in calls] == ["tushare_proxy", "tushare", "legacy"]


def test_host_foreign_loader_preserves_financials_when_all_current_statement_calls_fail(tmp_path, monkeypatch):
    from research_system.adapters.vendors.tushare_foreign_equity_adapter import load_foreign_snapshot
    calls = []
    fake_clients(monkeypatch, {"tushare_proxy": {"us_fina_indicator": [indicator()], "us_income": TimeoutError(),
                                               "us_balancesheet": PermissionError(), "us_cashflow": PermissionError()}}, calls)
    result = load_foreign_snapshot(settings=configured(tmp_path), source_id="tushare_proxy", symbol="NVDA",
        snapshot_type="fundamental", target_date=date(2026, 9, 24), historical=False)
    assert result["financial_data"]["roe"] == "12.5%"
    assert len(result["foreign_source_audit"]["interface_errors"]) == 3
    assert "financial_statements" not in result


def test_explicit_us_suffix_reaches_foreign_skill_chain(tmp_path, monkeypatch):
    from domain_packs.finance_ashare.skills.fundamental_snapshot.skill import FundamentalSnapshotSkill
    from research_system.adapters.vendors.provider_registry import VendorProviderRegistry
    calls = []
    fake_clients(monkeypatch, {"tushare_proxy": {"us_fina_indicator": [indicator()]}}, calls)
    skill = FundamentalSnapshotSkill(VendorProviderRegistry(configured(tmp_path)))
    skill.adapters = {}
    result = skill.run(query="financial", symbol="NVDA.US", as_of_date=date(2026, 9, 24))
    assert result["symbol"] == "NVDA"
    assert result["facts"]["financial_data"]["roe"] == "12.5%"
    assert [source for source, _, _ in calls] == ["tushare_proxy", "tushare"]
