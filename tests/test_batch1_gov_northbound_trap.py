"""Unit tests for Batch 1 fixes:
1. 11_governance.insider_trades_1y (executive-only holder_type='G' + verified zero-trade contract)
2. 12_capital_flow.northbound (HKEX quarterly hk_hold with 10-day PIT disclosure buffer + QoQ trend)
3. 18_trap (4 contract fields mapped, anti-false-negative guard, quantitative anomaly checks)
"""
from __future__ import annotations

from datetime import date

from research_system.adapters.vendors.tushare_capital_enrichment import enrich_capital_flow
from research_system.adapters.vendors.tushare_dimension_router import collect_governance
from research_system.adapters.vendors.trap_signals_policy import normalize_trap_result
from research_system.market_data.native_field_contracts import (
    native_allowed_empty_fields,
    native_field_quality,
)


class _StubQueries:
    def __init__(self, target: date, responses: dict[str, list[dict]], fail_apis: set[str] | None = None):
        self.target = target
        self._responses = responses
        self._fail = fail_apis or set()
        self.errors: list[dict] = []
        self.interfaces: list[str] = []
        self.queries: list[dict] = []

    def rows(self, api: str, *, optional: bool = False, paginate: bool = False, **params):
        self.interfaces.append(api)
        if api in self._fail:
            self.errors.append({"api": api, "error_type": "PermissionError"})
            if optional:
                return []
            raise PermissionError(api)
        return list(self._responses.get(api, []))


def test_governance_insider_trades_filters_only_executive_type_g():
    q = _StubQueries(
        date(2026, 9, 24),
        {
            "stock_basic": [{"ts_code": "002371.SZ", "name": "北方华创", "act_name": "北京电控"}],
            "pledge_detail": [],
            "stk_holdertrade": [
                {"ts_code": "002371.SZ", "ann_date": "20260921", "holder_name": "机构专用", "holder_type": "P", "in_de": "DE", "change_vol": 100000.0},
                {"ts_code": "002371.SZ", "ann_date": "20260530", "holder_name": "员工持股计划", "holder_type": "C", "in_de": "IN", "change_vol": 22100.0},
            ],
        },
    )
    data = collect_governance(q, "002371.SZ", historical=True)
    assert len(data["ownership_changes"]) == 2
    assert data["insider_trades_1y"] == []
    cov = data["insider_trades_coverage"]
    assert cov["query_status"] == "success"
    assert cov["executive_trades_count"] == 0
    assert cov["non_executive_excluded_count"] == 2
    assert native_allowed_empty_fields("11_governance", {"raw": data}) == {
        "insider_trades_1y": "governance_verified_no_executive_trades_1y"
    }
    quality = native_field_quality("11_governance", {"raw": data})
    assert "insider_trades_1y" not in quality["missing_optional"]
    assert quality["empty_value_policy"] == "governance_insider_proof_v1"


def test_governance_insider_trades_retains_type_g_and_computes_net_direction():
    q = _StubQueries(
        date(2026, 9, 24),
        {
            "stock_basic": [{"ts_code": "000811.SZ", "name": "冰轮环境", "act_name": "烟台国资"}],
            "pledge_detail": [],
            "stk_holdertrade": [
                {"ts_code": "000811.SZ", "ann_date": "20260924", "holder_name": "孙秀欣", "holder_type": "G", "in_de": "DE", "change_vol": 36562.0},
                {"ts_code": "000811.SZ", "ann_date": "20260920", "holder_name": "机构专用", "holder_type": "P", "in_de": "IN", "change_vol": 500000.0},
            ],
        },
    )
    data = collect_governance(q, "000811.SZ", historical=True)
    assert len(data["insider_trades_1y"]) == 1
    assert data["insider_trades_1y"][0]["holder_name"] == "孙秀欣"
    assert data["insider_trades_coverage"]["net_direction"] == "net_sell"


def test_northbound_quarterly_hk_hold_applies_pit_buffer_and_qoq_change():
    q = _StubQueries(
        date(2026, 9, 24),
        {
            "hk_hold": [
                {"ts_code": "002371.SZ", "trade_date": "20260930", "vol": 74883171, "ratio": 10.29, "exchange": "SZ"},
                {"ts_code": "002371.SZ", "trade_date": "20260630", "vol": 94340308, "ratio": 13.00, "exchange": "SZ"},
                {"ts_code": "002371.SZ", "trade_date": "20260331", "vol": 95306363, "ratio": 13.14, "exchange": "SZ"},
            ],
        },
    )
    res = enrich_capital_flow(q, "002371.SZ", {})
    nb = res["northbound"]
    assert nb["cadence"] == "quarterly_hkex_disclosure"
    assert nb["latest_period"] == "2026-06-30"
    assert nb["latest_ratio_pct"] == 13.0
    assert nb["qoq_vol_change"] == 94340308 - 95306363
    assert nb["trend"] == "季度减持"
    # Verify 10-day PIT buffer blocks 2026-06-30 on 2026-07-05
    q_early = _StubQueries(date(2026, 7, 5), q._responses)
    res_early = enrich_capital_flow(q_early, "002371.SZ", {})
    assert res_early["northbound"]["latest_period"] == "2026-03-31"


def test_trap_guard_blocks_false_safe_when_ddgs_empty_and_maps_contract_fields():
    fake_native = {
        "ticker": "002371.SZ",
        "data": {
            "trap_level": "🟢 安全",
            "trap_score": 9,
            "signals_hit": "0/8",
            "signals_hit_count": 0,
            "signals_hit_detail": [],
            "snippets": {f"signal_{i}": [] for i in range(1, 9)},
            "supplementary_inputs": {
                "price_history": [
                    {"trade_date": f"202609{day:02d}", "close": 400.0 + day, "pct_chg": 0.5}
                    for day in range(1, 21)
                ],
                "financial_indicators": [{"end_date": "20260630", "roe": 12.5, "netprofit_yoy": 18.0}],
            },
        },
        "source": "web_search:ddgs",
    }
    normalized = normalize_trap_result(fake_native, as_of_date=None)
    d = normalized["data"]
    assert d["risk_score"] is None
    assert d["trap_score"] is None
    assert "安全" not in d["trap_level"]
    assert "未完成全面排查" in d["trap_likelihood"]
    assert d["trap_coverage"]["false_safe_guard_triggered"] is True
    assert d["trap_coverage"]["quant_checks_complete"] is True
    assert d["pump_dump_signals"] == []
    assert d["warning_flags"] == []


def test_trap_quant_detects_pump_dump_and_fundamental_mismatch():
    bars = [{"trade_date": f"202609{i:02d}", "close": 10.0 + i * 0.8, "pct_chg": 5.0} for i in range(1, 11)]
    bars += [{"trade_date": f"202609{i:02d}", "close": 18.0 - (i - 10) * 0.6, "pct_chg": -4.0} for i in range(11, 21)]
    payload = {
        "ticker": "300001.SZ",
        "data": {
            "supplementary_inputs": {
                "price_history": bars,
                "financial_indicators": [{"end_date": "20260630", "roe": -8.5, "netprofit_yoy": -72.0}],
            },
        },
    }
    normalized = normalize_trap_result(payload, as_of_date=date(2026, 9, 24))
    d = normalized["data"]
    assert d["risk_score"] is not None and d["risk_score"] >= 35
    assert len(d["pump_dump_signals"]) >= 1
    assert len(d["warning_flags"]) >= 1
    assert "风险" in d["trap_likelihood"]
