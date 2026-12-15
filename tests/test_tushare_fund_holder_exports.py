from datetime import date
from typing import cast
from unittest.mock import Mock, patch

from research_system.adapters.tushare import fund_holders
from research_system.adapters.tushare.queries import Rows
from research_system.adapters.vendors import tushare_fund_holders_enrichment as exports
from research_system.adapters.vendors.tushare_dimension_router import DimensionQueries


def test_public_fund_holder_exports_are_shared() -> None:
    assert exports.enrich_fund_holders is fund_holders.enrich_fund_holders
    assert exports.finalize_fund_holders is fund_holders.finalize_fund_holders


def test_latest_visible_nav_and_tenure_use_daily_publication_cutoff() -> None:
    q = DimensionQueries(Mock(timeout=5.0), date(2026, 9, 24))
    code = "000002.OF"
    data: dict[str, object] = {"funds": [{"fund_code": code, "position_pct": 1.0}]}
    releases = ["20260922", "20260924", "20260923"]
    manager = {"ts_code": code, "name": "李", "begin_date": "20220101", "end_date": "20261231"}
    responses: dict[str, Rows] = {
        "fund_basic": [{"ts_code": code, "name": "主动精选"}],
        "fund_manager": [{**manager, "ann_date": day} for day in releases],
        "fund_nav": [
            {"ts_code": code, "nav_date": "20260921", "ann_date": day, "accum_nav": int(day[-2:])}
            for day in releases
        ],
    }

    def query(api: str, **params: object) -> Rows:
        return responses[api]

    with patch.dict("os.environ", {"UZI_FUND_STATS_TOP": "1"}), patch.object(q, "rows", side_effect=query):
        for clock, selected in [("23:59:58", "20260923"), ("23:59:59", "20260924")]:
            q.cutoff_at = f"2026-09-24T{clock}+08:00"
            result = exports.enrich_fund_holders(q, "002371.SZ", data, historical=True)
            tenures = cast(dict[str, Rows], result["fund_manager_disclosures"])
            evidence = cast(dict[str, Rows], result["fund_nav_evidence"])
            assert tenures[code] == [{**manager, "ann_date": selected, "end_date": None}]
            assert [r["ann_date"] for r in evidence[code]] == [selected]
    assert responses["fund_manager"][0]["end_date"] == "20261231"
