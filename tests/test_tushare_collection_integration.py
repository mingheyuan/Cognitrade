from datetime import date
from pathlib import Path
from unittest.mock import MagicMock

import pandas as pd
import pytest

from domain_packs.finance_ashare.skills.market_snapshot.skill import MarketSnapshotSkill
from domain_packs.finance_ashare.skills.uzi_source_snapshot.skill import ValuationSnapshotSkill
from domain_packs.finance_ashare.tools import snapshot_collector
from research_system.adapters.tushare import router as ts_router
from research_system.adapters.vendors import tushare_dimension_router
from research_system.adapters.vendors.provider_registry import VendorProviderRegistry
from research_system.adapters.vendors.tushare_utils import tushare_code
from research_system.runtime.platform.settings import Settings


def configured(tmp_path):
    return Settings.from_env(tmp_path).model_copy(update={
        'tushare_proxy_token': 'proxy-secret', 'tushare_token': 'official-secret',
        'tushare_proxy_url': 'https://proxy.example.test', 'provider_policy_overrides': {},
    })


def test_direct_market_skill_attempts_each_distinct_endpoint_before_other_sources(tmp_path, monkeypatch):
    monkeypatch.setattr('research_system.adapters.vendors.provider_registry.find_spec', lambda _: object())
    registry = VendorProviderRegistry(configured(tmp_path))
    skill = MarketSnapshotSkill(registry)
    assert skill.adapters['tushare_proxy_market'].token == 'proxy-secret'
    assert skill.adapters['tushare_market'].token == 'official-secret'
    assert skill.adapters['tushare_market'].endpoint is None
    calls = []

    class Adapter:
        def __init__(self, name, fail): self.name, self.fail = name, fail
        def get_market_snapshot(self, **kwargs):
            calls.append(self.name)
            if self.fail: raise PermissionError('permission denied with private detail')
            return {'bars': [{'date': '2026-09-24', 'close': 10}], 'latest_bar': {'close': 10}}
        def get_market_overview(self, **kwargs): return {'latest_price': 10}

    skill.adapters = {p: Adapter(p, p.startswith('tushare')) for p in
                      ['tushare_proxy_market', 'tushare_market', 'akshare_market']}
    result = skill.run(query='data', symbol='002371.SZ', as_of_date=date(2026, 9, 24))
    assert calls == ['tushare_proxy_market', 'tushare_market', 'akshare_market']
    assert result['source']['provider_id'] == 'akshare_market'
    assert 'private detail' not in str(result)


def test_historical_noncore_merge_keeps_primary_values_and_actual_field_sources(tmp_path, monkeypatch):
    primary = {
        'ticker': '002371.SZ', 'data': {'pe': 5}, 'source': 'tushare_proxy:valuation',
        '_source': {'provider_id': 'tushare_proxy_valuation', 'source_id': 'tushare_proxy', 'vendor': 'tushare_proxy'},
        'field_sources': {'pe': 'tushare_proxy_valuation'},
        '_pipeline': {'quality': 'partial'},
    }
    seen = []
    def preferred(dimension, ticker, **kwargs):
        seen.append((dimension, ticker, kwargs['as_of_date']))
        return primary
    monkeypatch.setattr(tushare_dimension_router, 'collect_preferred_dimension', preferred)
    skill = ValuationSnapshotSkill(VendorProviderRegistry(configured(tmp_path)))
    monkeypatch.setattr(skill, '_collect', lambda **_: {
        'valuation': {'pe': 99, 'pb': 2}, 'availability': 'degraded',
        '_source': {'provider_id': 'akshare_valuation', 'source_id': 'akshare', 'vendor': 'akshare'},
    })
    result = skill.run(query='data', symbol='002371.SZ', as_of_date=date(2026, 9, 24))
    assert seen == [('10_valuation', '002371.SZ', date(2026, 9, 24))]
    data = result['facts']['_uzi_raw_result']['data']
    assert data['pe'] == 5 and data['pb'] == 2
    assert result['field_sources']['pb'] == 'akshare_valuation'
    assert result['source']['source_id'] == 'tushare_proxy'
    assert snapshot_collector._point_in_time_uzi_projection('valuation', result['facts'])['pe'] == 5


def test_native_root_projection_retains_endpoint_identity_and_provenance():
    envelope = {
        'data': {'price': 10, 'name': '公司', 'industry': '半导体'}, 'source': 'tushare_proxy:market',
        '_source': {'source_id': 'tushare_proxy', 'provider_id': 'tushare_proxy_market', 'vendor': 'tushare_proxy'},
        '_source_trace': [{'source_id': 'tushare_proxy', 'provider_id': 'tushare_proxy_market', 'status': 'available'}],
        'field_sources': {'price': 'tushare_proxy_market'},
    }
    result = snapshot_collector._project_uzi_symbol_snapshot(
        query='data', requested_symbol='002371.SZ', snapshot_type='market',
        symbol_result={'dimensions': {'0_basic': envelope}, '_uzi_execution': {'lane': 'pipeline'}},
    )
    assert result['source']['source_id'] == 'tushare_proxy'
    assert result['source']['provider_id'] == 'tushare_proxy_market'
    assert result['field_sources']['price'] == 'tushare_proxy_market'


def test_bse_symbol_preserves_explicit_exchange():
    assert tushare_code('920001.BJ') == '920001.BJ'
    assert tushare_code('920001') == '920001.BJ'
    assert tushare_code('000001.SH') == '000001.SH'


def adjusted_client(*, factors_missing=False):
    client = MagicMock()
    daily, factors = [], []
    for index, day in enumerate(pd.date_range('2025-03-24', '2026-09-24', freq='B')):
        factor = 1 if day.date() < date(2026, 7, 3) else 2
        close = 100 + index * .5
        raw = close * 2 / factor
        daily.append({'trade_date': day.strftime('%Y%m%d'), 'open': raw - 1, 'high': raw + 2,
                      'low': raw - 2, 'close': raw, 'pre_close': raw - .5, 'vol': 100, 'amount': 25})
        factors.append({'trade_date': day.strftime('%Y%m%d'), 'adj_factor': factor})
    client.daily.return_value = pd.DataFrame(daily[::-1])
    client.adj_factor.return_value = pd.DataFrame(factors[:-1] if factors_missing else factors[::-1])
    client.query.return_value = pd.DataFrame()
    return client


def test_preferred_kline_prices_indicators_returns_and_provenance_share_qfq_basis(tmp_path, monkeypatch):
    from research_system.adapters.vendors.uzi_kline_projection import native_kline_data
    from research_system.market_data.uzi_adapter import UziSnapshotAdapter
    from research_system.runtime import event_store as otel

    client = adjusted_client()
    monkeypatch.setattr(ts_router, 'create_tushare_client', lambda *_args, **_kwargs: client)
    monkeypatch.setattr('research_system.adapters.tushare.market.create_tushare_client',
                        lambda *_args, **_kwargs: client)
    result = tushare_dimension_router.collect_preferred_dimension('2_kline', '002371.SZ',
        settings=configured(tmp_path), as_of_date=date(2026, 9, 24))
    data = snapshot_collector._point_in_time_uzi_projection('kline', {'_uzi_raw_result': result})
    bars = data['kline_daily']
    assert data['ohlcv_adjustment'] == 'qfq'
    assert bars == data['ohlcv']
    assert bars[0]['close'] == 100
    assert bars[-1]['close'] == 100 + (len(bars) - 1) * .5
    native = native_kline_data(bars)
    for n in (5, 10, 20, 60, 120, 200):
        key = f'ma{n}'
        assert data['indicators'][key] == native['indicators'][key]
        assert data['indicators'][key] == pytest.approx(sum(r['close'] for r in bars[-n:]) / n)
    for field in ('ma5', 'ma20', 'ma60'):
        assert data[field] == data['indicators'][field]
    for field, boundary in (('price_change_1m', '2026-08-24'), ('price_change_3m', '2026-06-24')):
        anchor = [r for r in bars if r['date'] <= boundary][-1]
        assert data[field] == pytest.approx((bars[-1]['close'] / anchor['close'] - 1) * 100)
        assert result['field_sources'][field]['adjustment'] == 'qfq'
        assert result['field_sources'][field]['anchor_date'] == anchor['date']
    assert {'daily', 'adj_factor'} <= set(result['_source_trace'][0]['interfaces'])
    snapshot = {'facts': {'_uzi_raw_result': result, **data}, 'field_sources': result['field_sources']}
    projected = UziSnapshotAdapter._field_source_projection(snapshot=snapshot, facts=snapshot['facts'],
        raw=data, provider_id='tushare_proxy_kline')
    observed = []
    monkeypatch.setattr(otel, 'telemetry_enabled', lambda: True)
    monkeypatch.setattr(otel, 'telemetry_event', lambda name, **kwargs: observed.append((name, kwargs)))
    otel.observe_data_fields(payload={'raw': data}, field_sources=projected,
                            attributes={'dimension': '2_kline', 'origin': 'provider'})
    fields = {kwargs['attributes']['field_path']: kwargs['attributes']
              for name, kwargs in observed if name == 'data.field'}
    assert fields['raw.price_change_1m']['origin_type'] == 'derived'
    assert fields['raw.price_change_3m']['provider'] == 'tushare_proxy_kline'
    assert fields['raw.kline_daily.*.close']['origin_type'] == 'derived'


def test_preferred_kline_incomplete_proxy_factors_fall_through_to_official(tmp_path, monkeypatch):
    clients = {'tushare_proxy': adjusted_client(factors_missing=True), 'tushare': adjusted_client()}
    factory = lambda *_args, **kwargs: clients[kwargs['source_id']]
    monkeypatch.setattr(ts_router, 'create_tushare_client', factory)
    monkeypatch.setattr('research_system.adapters.tushare.market.create_tushare_client', factory)
    result = tushare_dimension_router.collect_preferred_dimension('2_kline', '002371.SZ',
        settings=configured(tmp_path), as_of_date=date(2026, 9, 24))
    assert result['_source']['source_id'] == 'tushare'
    assert result['_source_trace'][0]['status'] == 'provider_unavailable'
    assert result['data']['ohlcv_adjustment'] == 'qfq'
    assert result['field_sources']['price_change_3m']['provider'] == 'tushare_kline'


def test_rolling_month_returns_use_calendar_boundaries_and_retain_real_zero():
    from research_system.adapters.vendors.uzi_kline_projection import rolling_price_changes

    bars = [{'date': day, 'close': close} for day, close in (
        ('2026-02-27', 50), ('2026-04-29', 99), ('2026-04-30', 100),
        ('2026-05-29', 100), ('2026-06-01', 999))]
    data = rolling_price_changes(bars, as_of_date=date(2026, 5, 31))
    assert data['price_change_1m'] == 0
    assert data['price_change_3m'] == 100
    proof = data['_field_provenance']['price_change_3m']
    assert proof['calendar_anchor_date'] == '2026-02-28'
    assert proof['anchor_date'] == '2026-02-27'
    assert proof['end_date'] == '2026-05-29'
    incomplete = rolling_price_changes(bars[1:], as_of_date=date(2026, 5, 31))
    assert incomplete['price_change_1m'] == 0
    assert 'price_change_3m' not in incomplete
