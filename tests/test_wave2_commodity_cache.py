from __future__ import annotations

from datetime import date
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pandas as pd

from research_system.adapters.vendors import tushare_commodity_adapter as commodity
from research_system.adapters.vendors import uzi_material_cost_evidence as cost_ev
from research_system.adapters.vendors.tushare_dimension_router import (
    DimensionQueries,
    collect_preferred_dimension,
)
from research_system.runtime.platform.settings import Settings


class _FakeCommodityClient:
    enable_commodity_cache = True

    def __init__(self, source_id: str = "tushare_proxy"):
        self.source_id = source_id
        self.timeout = 15.0
        self.calls: list[tuple[str, dict]] = []

    def set_timeout(self, timeout: float) -> None:
        self.timeout = timeout

    def query(self, api: str, **params) -> pd.DataFrame:
        self.calls.append((api, dict(params)))
        if api == "index_member_all":
            return pd.DataFrame(
                [
                    {
                        "ts_code": params.get("ts_code", "688012.SH"),
                        "in_date": "20200101",
                        "out_date": None,
                        "l2_name": "半导体",
                    }
                ]
            )
        if api == "fut_daily":
            return pd.DataFrame(
                [
                    {
                        "ts_code": params["ts_code"],
                        "trade_date": "20261108",
                        "close": 70000.0,
                    },
                    {
                        "ts_code": params["ts_code"],
                        "trade_date": "20261109",
                        "close": 71400.0,
                    },
                ]
            )
        if api == "fut_mapping":
            return pd.DataFrame(
                [
                    {
                        "ts_code": params["ts_code"],
                        "trade_date": "20261109",
                        "mapping_ts_code": "CU2612.SHF",
                    }
                ]
            )
        if api == "fut_inv_weekly":
            return pd.DataFrame()
        return pd.DataFrame()


def test_commodity_cache_isolates_8_materials_550d_vs_9_futures_140d_and_replays_queries():
    commodity.clear_commodity_price_cache()
    target = date(2026, 11, 9)
    client = _FakeCommodityClient("tushare_proxy")
    deps = {
        "0_basic": {
            "data": {"industry": "光学光电子"},
            "historical_reconstruction": {
                "safe": True,
                "requested_as_of_date": target.isoformat(),
            },
        }
    }

    q1 = DimensionQueries(client, target)
    mat_1 = commodity.collect_commodity_dimension(
        "8_materials", q1, "688012.SH", dependencies=deps, historical=True
    )
    assert mat_1["core_material"] == "玻璃 / 铜"
    fut_calls_after_first = [c for c in client.calls if c[0] in {"fut_daily", "fut_mapping"}]
    assert len(fut_calls_after_first) == 4  # FG.ZCE + CU.SHF (daily + mapping)

    # Identical (source_id, ts_code, 550d window) on another stock MUST hit cache & replay q2.queries/interfaces
    q2 = DimensionQueries(client, target)
    mat_2 = commodity.collect_commodity_dimension(
        "8_materials", q2, "688256.SH", dependencies=deps, historical=True
    )
    assert mat_2["core_material"] == "玻璃 / 铜"
    assert len([c for c in client.calls if c[0] in {"fut_daily", "fut_mapping"}]) == 4
    assert "fut_daily" in q2.interfaces
    assert any(row.get("api") == "fut_daily" and row.get("query_window") for row in q2.queries)

    # 9_futures (140d window) MUST NOT collide with 8_materials (550d window)!
    q3 = DimensionQueries(client, target)
    fut_3 = commodity.collect_commodity_dimension(
        "9_futures", q3, "688012.SH", dependencies=deps, historical=True
    )
    assert fut_3["linked_contract"] == "玻璃"
    fut_calls_after_9 = [c for c in client.calls if c[0] == "fut_daily"]
    # New call for 140d start_date
    assert len(fut_calls_after_9) == 3
    assert fut_calls_after_9[-1][1]["start_date"] != fut_calls_after_first[0][1]["start_date"]


def test_commodity_cache_respects_lru_maxsize_and_ttl(monkeypatch):
    commodity.clear_commodity_price_cache()
    monkeypatch.setattr(commodity, "_COMMODITY_CACHE_MAXSIZE", 2)
    now = [1000.0]
    monkeypatch.setattr(commodity, "monotonic", lambda: now[0])

    client = _FakeCommodityClient("tushare_proxy")
    q = DimensionQueries(client, date(2026, 11, 9))

    for code in ("CU.SHF", "FG.ZCE", "AU.SHF"):
        commodity._cached_commodity_rows(
            q, "fut_daily", ts_code=code, start_date="20250501", end_date="20261109"
        )
    assert len(commodity._COMMODITY_CACHE) == 2
    assert ("tushare_proxy", "CU.SHF", "20250501", "20261109", "fut_daily") not in commodity._COMMODITY_CACHE

    # Hitting FG.ZCE while valid uses cache
    before_calls = len(client.calls)
    commodity._cached_commodity_rows(
        q, "fut_daily", ts_code="FG.ZCE", start_date="20250501", end_date="20261109"
    )
    assert len(client.calls) == before_calls

    # Advancing clock past 3600s expires entry and triggers refetch
    now[0] += 3601.0
    commodity._cached_commodity_rows(
        q, "fut_daily", ts_code="FG.ZCE", start_date="20250501", end_date="20261109"
    )
    assert len(client.calls) == before_calls + 1


def test_8_materials_early_break_skips_secondary_source():
    commodity.clear_commodity_price_cache()
    settings = Settings.from_env(Path(__file__).resolve().parents[1]).model_copy(
        update={
            "tushare_proxy_token": "tok-proxy",
            "tushare_proxy_url": "https://proxy.example.com",
            "tushare_token": "tok-official",
        }
    )
    proxy_client = _FakeCommodityClient("tushare_proxy")
    official_client = _FakeCommodityClient("tushare")
    deps = {
        "0_basic": {
            "data": {"industry": "光学光电子"},
            "historical_reconstruction": {
                "safe": True,
                "requested_as_of_date": "2026-11-09",
            },
        }
    }

    def _client_factory(token, **kwargs):
        return proxy_client if kwargs.get("source_id") == "tushare_proxy" else official_client

    with patch(
        "research_system.adapters.vendors.tushare_dimension_router.create_tushare_client",
        side_effect=_client_factory,
    ):
        result = collect_preferred_dimension(
            dimension="8_materials",
            ticker="688012.SH",
            settings=settings,
            as_of_date="2026-11-09",
            dependencies=deps,
        )
    assert result["source"] == "tushare_proxy:materials"
    assert len(result["_source_trace"]) == 1
    assert official_client.calls == []


def test_cost_share_parse_cache_reuses_default_reader_by_symbol_published_url():
    cost_ev.clear_cost_share_cache()
    read_calls = []
    page_text = (
        "公司2025年年度报告\n"
        "5．营业成本构成\n"
        "单位：元\n"
        "行业分类 项目\n"
        "2025 年 2024 年\n"
        "金额 占营业成本比重 金额 占营业成本比重\n"
        "电子工艺装备\n"
        "材料费 60.00 60.00% 50.00 50.00%\n"
        "小计 80.00 80.00% 80.00 80.00%\n"
        "电子元器件\n"
        "材料费 10.00 10.00% 10.00 10.00%\n"
        "小计 20.00 20.00% 20.00 20.00%\n"
        "6．报告期合并范围\n"
    )

    def _mock_read(doc, *, deadline):
        read_calls.append((doc["url"], doc["published_at"]))
        return [(33, page_text)], {
            "document_sha256": "abc123",
            "document_pages_total": 33,
            "document_pages_read": 33,
            "document_text_truncated": False,
        }

    def _mock_notice(code, target, *, deadline):
        return {
            "results": [
                {
                    "title": "公司：2025年年度报告",
                    "security_code": "688012",
                    "issuer": "公司",
                    "url": "https://static.cninfo.com.cn/finalpage/2026-04-18/1225122918.PDF",
                    "published_at": "2026-04-18",
                    "announcement_id": "1225122918",
                    "provider_id": "cninfo_announcement_fulltext",
                    "catalog_receipt_sha256": "listing-hash",
                }
            ],
            "source_trace": [],
        }

    settings = SimpleNamespace(tushare_proxy_token="", tushare_proxy_url="", tushare_token="")
    with patch.object(cost_ev, "_read_document", side_effect=_mock_read):
        r1, _, _ = cost_ev.collect_cost_share(
            "688012.SH",
            date(2026, 11, 9),
            settings=settings,
            deadline=9e9,
            notice_search=_mock_notice,
        )
        r2, _, _ = cost_ev.collect_cost_share(
            "688012.SH",
            date(2026, 11, 10),
            settings=settings,
            deadline=9e9,
            notice_search=_mock_notice,
        )
    assert r1["cost_share_details"]["value_pct"] == 70.0
    assert r2["cost_share_details"]["value_pct"] == 70.0
    assert len(read_calls) == 1
