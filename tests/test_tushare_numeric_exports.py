from datetime import date
from typing import cast

from research_system.adapters.tushare import numeric, research, valuation
from research_system.adapters.tushare.queries import Rows
from research_system.adapters.vendors import tushare_numeric_enrichment as exports


class _Reports:
    target = date(2026, 9, 24)

    def __init__(self, records: dict[str, Rows]) -> None:
        self.records = records
        self.calls: list[str] = []

    def rows(self, api: str, **params: object) -> Rows:
        self.calls.append(api)
        return self.records[api]


def test_enrichment_exports_keep_original_imports_working() -> None:
    assert exports.enrich_basic is numeric.enrich_basic
    assert exports.enrich_chain is research.enrich_chain
    assert exports.enrich_governance is research.enrich_governance
    assert exports.enrich_peers is research.enrich_peers
    assert exports.enrich_research is research.enrich_research
    assert exports.enrich_valuation is valuation.enrich_valuation
    assert exports.financial_extra_projection is numeric.financial_extra_projection
    assert exports.visible_dividends is numeric.visible_dividends


def test_cashflow_uses_latest_visible_revision_and_prior_comparable_period() -> None:
    rows: Rows = [
        {
            "end_date": period,
            "ann_date": announcement,
            "n_cashflow_act": cash,
            "c_pay_acq_const_fiolta": capex,
        }
        for period, announcement, cash, capex in [
            ("20250630", "20250801", 45, 7),
            ("20251231", "20260320", 100, -20),
            ("20260630", "20260801", 50, 10),
            ("20260630", "20260920", 60, 12),
            ("20260630", "20260925", 180, 5),
        ]
    ]
    query = _Reports({"cashflow": rows})
    result = exports.enrich_valuation(query, "002371.SZ", {})
    basis = cast(numeric.Row, result["dcf_basis"])
    assert basis["fcf_ttm_yuan"] == 90
    assert basis["published_at"] == "2026-09-20"
    assert basis["periods_used"] == ["2026-06-30", "2025-12-31", "2025-06-30"]
    assert query.calls == ["cashflow"]


def test_unusable_document_url_keeps_metadata_without_pdf() -> None:
    query = _Reports(
        {
            "research_report": [
                {
                    "trade_date": "20260810",
                    "ts_code": "002371.SZ",
                    "title": "半年报",
                    "inst_csname": "研究所",
                    "url": "https://[invalid",
                    "abstr": "摘要",
                }
            ]
        }
    )
    result = exports.enrich_research(query, "002371.SZ", {})
    documents = cast(Rows, result["research_documents"])
    assert documents[0]["summary"] == "摘要"
    assert "pdf" not in documents[0]
    assert result["recent_reports"] == documents
