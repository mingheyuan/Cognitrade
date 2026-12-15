from datetime import date

import pytest

from research_system.adapters.tushare.capital_enrichment import enrich_capital_flow
from research_system.adapters.tushare.queries import Rows
from research_system.adapters.vendors import tushare_capital_enrichment

SYMBOL = "600000.SH"


class Disclosures:
    institutional_coverage: dict[str, object]

    def __init__(self, target: date) -> None:
        self.target = target

    def rows(self, api: str, **params: object) -> Rows:
        if api == "hk_hold":
            return [
                {"ts_code": SYMBOL, "trade_date": "20260930", "vol": 20},
                {"ts_code": SYMBOL, "trade_date": "20260630", "vol": 0},
            ]
        return []


@pytest.mark.parametrize(
    ("day", "latest", "change"), [(9, "2026-06-30", None), (10, "2026-09-30", 20)]
)
def test_disclosure_buffer(day: int, latest: str, change: int | None) -> None:
    assert enrich_capital_flow is tushare_capital_enrichment.enrich_capital_flow
    queries = Disclosures(date(2026, 10, day))
    result = enrich_capital_flow(queries, SYMBOL, {})
    holding = result["northbound"]
    assert isinstance(holding, dict)
    assert holding["latest_period"] == latest
    assert holding["qoq_vol_change"] == change
    assert holding["qoq_ratio_change_pct"] is None
    assert (
        queries.institutional_coverage["publication_cutoff"]
        == queries.target.isoformat()
    )


def test_existing_values_keep_their_original_evidence() -> None:
    inputs = {
        "northbound": {"latest_vol": 3},
        "_field_provenance": {"northbound": {"origin": "verified"}},
    }
    original = Disclosures(date(2026, 10, 10))
    output = enrich_capital_flow(original, SYMBOL, inputs)
    assert output["northbound"] == {"latest_vol": 3}
    assert output["_field_provenance"] == {"northbound": {"origin": "verified"}}
    assert output["_field_provenance"] is not inputs["_field_provenance"]
    assert "capital_flow_coverage" not in inputs
