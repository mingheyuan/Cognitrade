from datetime import date
from unittest.mock import Mock

from research_system.adapters.tushare import kline, pledge
from research_system.adapters.tushare.client import (
    create_tushare_client,
    market_cache_source,
)
from research_system.adapters.tushare.queries import Rows
from research_system.adapters.vendors import (
    tushare_kline_enrichment,
    tushare_pledge_status,
)


def test_old_disclosure_exports() -> None:
    assert tushare_kline_enrichment.enrich_kline is kline.enrich_kline
    assert tushare_pledge_status.enrich_pledge_status is pledge.enrich_pledge_status


def test_cache_source_preserves_external_key() -> None:
    internal = create_tushare_client(
        "fixture", endpoint="https://fixture.invalid", source_id="test_proxy"
    )
    assert market_cache_source(internal) == "test_proxy"
    assert market_cache_source(Mock(spec=["query"])) == "unknown"
    assert market_cache_source(Mock(source_id="custom")) == "custom"


class Chips:
    target = date(2026, 9, 24)
    cutoff_at: str | None = "2026-09-24T10:59:59Z"

    def rows(self, api: str, **params: object) -> Rows:
        return [{"trade_date": "20260924", "winner_rate": 0, "cost_50pct": 5}]


def test_chip_publication_is_visible_at_seven_local_time() -> None:
    q = Chips()
    base: dict[str, object] = {"high": 6.0}
    assert kline.enrich_kline(q, "600000.SH", base) is base
    q.cutoff_at = "2026-09-24T11:00:00Z"
    result = kline.enrich_kline(q, "600000.SH", base)
    chip = result["chip_distribution"]
    assert isinstance(chip, dict)
    assert chip["profit_ratio"] == 0
    assert chip["concentration_70"] is None
    assert "chip_distribution" not in base
