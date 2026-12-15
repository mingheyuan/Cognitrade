from copy import deepcopy
from datetime import date, datetime, timezone
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from research_system.adapters.vendors.tushare_fx_adapter import (
    FxRates,
    collect_preferred_fx_rates,
    select_year_observation,
)
from research_system.adapters.vendors.uzi_global_peer_adapter import (
    YahooFxProvider,
    apply_yearly_fx,
)

TARGET = date(2026, 9, 24)


def settings(proxy="proxy-test", official="official-test"):
    return SimpleNamespace(tushare_proxy_token=proxy, tushare_proxy_url="https://proxy.example.invalid",
                           tushare_token=official, tushare_request_timeout_seconds=1)


class Frame:
    def __init__(self, rows):
        self.rows, self.empty = deepcopy(rows), not rows

    def to_dict(self, *_):
        return deepcopy(self.rows)


class Client:
    def __init__(self, source, calls, handler):
        self.source, self.calls, self.handler = source, calls, handler

    def query(self, api, **params):
        self.calls.append((self.source, api, params))
        value = self.handler(self.source, api, params)
        if isinstance(value, Exception):
            raise value
        return Frame(value)


def quote(pair, day, bid, ask=None, **extra):
    return {"ts_code": pair, "trade_date": day, "bid_close": bid,
            "ask_close": bid if ask is None else ask, "exchange": "FXCM", **extra}


def all_years(pair, bid=2, ask=4):
    return [quote(pair, "20241231", bid, ask), quote(pair, "20250630", bid, ask), quote(pair, "20260923", bid, ask)]


def factory(calls, handler):
    return lambda *args, **kwargs: Client(kwargs["source_id"], calls, handler)


def test_proxy_wins_every_year_and_each_query_is_bounded_to_one_year():
    calls = []
    def handler(source, api, params):
        if api == "fx_obasic":
            return []
        assert params["ts_code"] == "EURUSD.FXCM"
        return all_years(params["ts_code"])
    with patch("research_system.adapters.vendors.tushare_fx_adapter.create_tushare_client", side_effect=factory(calls, handler)):
        rates = collect_preferred_fx_rates("EUR", "USD", 2, settings=settings(), as_of_date=TARGET)
    assert rates == {"2024": 3, "2025": 3, "2026": 3}
    assert {source for source, _, _ in calls} == {"tushare_proxy"}
    daily = [p for _, api, p in calls if api == "fx_daily"]
    assert len(daily) == 3
    assert all(p["start_date"][:4] == p["end_date"][:4] for p in daily)
    assert all(p["end_date"] <= "20260923" for p in daily)
    assert all(p["limit"] == 1000 and p["offset"] == 0 for p in daily)
    assert rates.metadata["2026"]["provider"] == "tushare_proxy"
    assert rates.metadata["2026"]["price_basis"] == "FXCM_bid_ask_close_midpoint_not_Yahoo_close"


def test_inverse_matches_native_reciprocal_of_annual_mean_not_mean_reciprocals():
    rows = [quote("USDEUR.FXCM", "20250101", 2), quote("USDEUR.FXCM", "20250102", 4)]
    rate, metadata = select_year_observation(rows, "USDEUR.FXCM", date(2025, 1, 1), date(2025, 12, 31), True)
    assert rate == round(1 / 3, 8)
    assert rate != (1 / 2 + 1 / 4) / 2
    assert metadata["method"] == "reciprocal_of_yearly_mean_bid_ask_close_midpoint"


def test_official_fills_only_years_missing_after_both_proxy_directions():
    calls = []
    def handler(source, api, params):
        if api == "fx_obasic":
            return []
        year, pair = params["start_date"][:4], params["ts_code"]
        if source == "tushare_proxy":
            if year == "2024" and pair == "EURUSD.FXCM":
                return [quote(pair, "20241231", 2)]
            if year == "2025" and pair == "USDEUR.FXCM":
                return [quote(pair, "20250630", 4)]
            return []
        return [quote(pair, "20260923", 6)]
    with patch("research_system.adapters.vendors.tushare_fx_adapter.create_tushare_client", side_effect=factory(calls, handler)):
        rates = collect_preferred_fx_rates("EUR", "USD", 2, settings=settings(), as_of_date=TARGET)
    assert rates == {"2024": 2, "2025": 0.25, "2026": 6}
    official_daily = [p for source, api, p in calls if source == "tushare" and api == "fx_daily"]
    assert len(official_daily) == 1 and official_daily[0]["start_date"].startswith("2026")
    sources = [source for source, _, _ in calls]
    assert max(i for i, source in enumerate(sources) if source == "tushare_proxy") < sources.index("tushare")


def test_page_failure_invalidates_that_year_and_falls_through():
    calls = []
    def handler(source, api, params):
        if api == "fx_obasic":
            return []
        pair, year = params["ts_code"], params["start_date"][:4]
        if source == "tushare_proxy":
            if year == "2026" and pair == "EURUSD.FXCM":
                if params["offset"] == 0:
                    return [quote(pair, "20260923", 100)] * 1000
                return TimeoutError()
            return []
        return all_years(pair, 2, 2)
    with patch("research_system.adapters.vendors.tushare_fx_adapter.create_tushare_client", side_effect=factory(calls, handler)):
        rates = collect_preferred_fx_rates("EUR", "USD", 2, settings=settings(), as_of_date=TARGET)
    assert rates["2026"] == 2
    assert rates.metadata["2026"]["provider"] == "tushare"
    assert any(api == "fx_daily" and p["offset"] == 1000 for _, api, p in calls)


def test_paginated_year_reads_all_pages_and_deduplicates_daily_observations():
    calls = []
    def handler(source, api, params):
        if api == "fx_obasic":
            return []
        pair = params["ts_code"]
        if params["start_date"].startswith("2025"):
            return [quote(pair, "20250601", 2)] * 1000 if params["offset"] == 0 else [quote(pair, "20250602", 4)]
        return all_years(pair, 2, 2)
    with patch("research_system.adapters.vendors.tushare_fx_adapter.create_tushare_client", side_effect=factory(calls, handler)):
        rates = collect_preferred_fx_rates("EUR", "USD", 2, settings=settings(), as_of_date=TARGET)
    assert rates["2025"] == 3
    assert rates.metadata["2025"]["observation_count"] == 2


def test_future_wrong_pair_and_one_sided_quotes_cannot_fill_gap():
    pair = "EURUSD.FXCM"
    rows = [quote(pair, "20260924", 999), quote("USDCNH.FXCM", "20260923", 999),
            quote(pair, "20260922", 2, -1), quote(pair, "20260921", None),
            quote(pair, "20260920", 4, 2), quote(pair, "20260919", 2, exchange="OTHER")]
    assert select_year_observation(rows, pair, date(2026, 1, 1), date(2026, 9, 23), False) is None
    assert select_year_observation([quote(pair, "20260101", 2), quote(pair, "20260101", 4)],
                             pair, date(2026, 1, 1), date(2026, 9, 23), False) is None


class Response:
    def __init__(self, rows):
        self.rows = rows
    def raise_for_status(self):
        pass
    def json(self):
        return {"chart": {"result": [{"timestamp": [int(datetime.fromisoformat(day).replace(tzinfo=timezone.utc).timestamp()) for day, _ in self.rows],
                    "indicators": {"quote": [{"close": [value for _, value in self.rows]}]}}]}}


class Session:
    def __init__(self, handler):
        self.handler, self.calls = handler, []
    def get(self, url, **kwargs):
        self.calls.append((url, kwargs))
        value = self.handler(url)
        if isinstance(value, Exception):
            raise value
        return Response(value)


def test_cny_does_not_alias_cnh_and_uses_yahoo_after_both_preferred_sources():
    calls = []
    def handler(source, api, params):
        assert api == "fx_obasic"  # Catalogue explicitly offers CNH, not CNY.
        return [{"ts_code": "USDCNH.FXCM", "classify": "FX", "exchange": "FXCM"}]
    yahoo = Session(lambda url: [("2026-09-23", 0.14)] if "CNYUSD=X" in url else [])
    with patch("research_system.adapters.vendors.tushare_fx_adapter.create_tushare_client", side_effect=factory(calls, handler)):
        provider = YahooFxProvider(session=yahoo, settings=settings(), as_of_date=TARGET)
        rates = provider.rates("CNY", "USD", 2)
    assert rates["2026"] == 0.14
    assert rates.metadata["2026"]["provider"] == "yahoo"
    assert [source for source, _, _ in calls] == ["tushare_proxy", "tushare"]
    assert all("CNH" not in url for url, _ in yahoo.calls)


def test_yahoo_cannot_overwrite_proxy_year_and_can_fill_remaining_year():
    calls = []
    def handler(source, api, params):
        return [quote(params["ts_code"], "20250630", 2)] if api == "fx_daily" and params["start_date"].startswith("2025") else []
    yahoo = Session(lambda url: [("2025-06-30", 99), ("2026-09-23", 3)] if "EURUSD=X" in url else [])
    with patch("research_system.adapters.vendors.tushare_fx_adapter.create_tushare_client", side_effect=factory(calls, handler)):
        rates = YahooFxProvider(session=yahoo, settings=settings(official=""), as_of_date=TARGET).rates("EUR", "USD", 2)
    assert rates["2025"] == 2 and rates["2026"] == 3
    assert rates.metadata["2025"]["provider"] == "tushare_proxy"
    assert rates.metadata["2026"]["provider"] == "yahoo"


def test_yahoo_history_uses_same_completed_gmt_cutoff_and_filters_server_response():
    yahoo = Session(lambda url: [("2026-09-22", 2), ("2026-09-23", 4), ("2026-09-24", 999), ("2023-01-01", 999)] if "EURUSD=X" in url else [])
    rates = YahooFxProvider(session=yahoo, settings=settings("", ""), as_of_date=TARGET).rates("EUR", "USD", 2)
    assert rates == {"2026": 3}
    assert rates.metadata["2026"]["observed_date"] == "2026-09-23"
    period2 = yahoo.calls[0][1]["params"]["period2"]
    assert datetime.fromtimestamp(period2, timezone.utc) == datetime(2026, 9, 24, tzinfo=timezone.utc)


def test_yahoo_direct_failure_still_attempts_inverse():
    yahoo = Session(lambda url: TimeoutError() if "EURUSD=X" in url else [("2025-01-01", 2), ("2025-01-02", 4)])
    rates = YahooFxProvider(session=yahoo, settings=settings("", ""), as_of_date=TARGET).rates("EUR", "USD", 2)
    assert rates["2025"] == round(1 / 3, 8)
    assert rates.metadata["2025"]["method"] == "reciprocal_of_yearly_mean_daily_close"


def test_identity_never_queries_any_external_source():
    yahoo = Session(lambda _: AssertionError("should not fetch"))
    with patch("research_system.adapters.vendors.tushare_fx_adapter.create_tushare_client") as create:
        rates = YahooFxProvider(session=yahoo, settings=settings(), as_of_date=TARGET).rates("USD", "USD", 2)
    assert rates == {"2024": 1, "2025": 1, "2026": 1}
    create.assert_not_called()
    assert not yahoo.calls


def test_fx_provenance_and_original_currency_values_survive_conversion_and_gaps():
    raw = {"currency": "JPY", "periods": {"2025-12-31": {"revenue": 1000, "net_income": -50},
                                         "2024-12-31": {"revenue": 900}}}
    rates = FxRates({"2025": 0.01}, metadata={"2025": {"provider": "tushare_proxy", "origin": "derived"}})
    converted = apply_yearly_fx(raw, rates)
    assert raw["periods"]["2025-12-31"] == {"revenue": 1000, "net_income": -50}
    assert converted["periods"]["2025-12-31"]["revenue"] == 1000
    assert converted["periods"]["2025-12-31"]["revenue_base"] == 10
    assert "revenue_base" not in converted["periods"]["2024-12-31"]
    assert converted["currency"] == "JPY"
    assert converted["fx_provenance"]["2025"]["provider"] == "tushare_proxy"


def test_invalid_currency_fails_before_network_and_expired_deadline_keeps_gap():
    with pytest.raises(ValueError):
        collect_preferred_fx_rates("CNY;", settings=settings(), as_of_date=TARGET)
    calls = []
    with patch("research_system.adapters.vendors.tushare_fx_adapter.create_tushare_client", side_effect=factory(calls, lambda *_: [])):
        rates = collect_preferred_fx_rates("EUR", settings=settings(), as_of_date=TARGET, deadline=0)
    assert rates == {} and not calls
    assert all(t["status"] == "provider_unavailable" for t in rates.trace)
