"""Metadata, ordering and ownership of the merged provider catalog."""

from dataclasses import replace

from research_system.adapters.vendors.data_source_registry import DataSourceRegistry
from research_system.adapters.vendors.uzi_source_catalog import UZI_SOURCE_ROWS


def test_catalog_extension_keeps_the_pinned_prefix_and_local_order() -> None:
    ids = [source.id for source in DataSourceRegistry().list_all()]
    assert ids[: len(UZI_SOURCE_ROWS)] == [row[0] for row in UZI_SOURCE_ROWS]
    assert ids[len(UZI_SOURCE_ROWS) :] == [
        "akshare",
        "eastmoney",
        "direct_http",
        "efinance",
        "tushare",
        "tushare_proxy",
        "xueqiu",
        "danjuan_public",
        "cninfo_events",
        "hottrend",
    ]
    assert len(ids) == len(set(ids))


def test_merged_disclosure_inherits_identity_and_adds_dimensions() -> None:
    source = DataSourceRegistry().get("cninfo")
    assert source is not None
    assert source.base_url == "http://www.cninfo.com.cn/"
    assert source.access == "http"
    assert source.tier == "tier1"
    assert source.official
    assert source.dims == ("events", "industry", "fundamental", "notice", "policy")
    assert source.upstream_dims == ("15_events", "7_industry", "1_financials")
    assert source.notes.endswith(
        "Official disclosure channel for notices and periodic reports."
    )


def test_explicit_sources_take_precedence_without_mutating_the_default_catalog() -> (
    None
):
    first, second = DataSourceRegistry().list_all()[:2]
    changed = replace(first, notes="custom")
    custom = DataSourceRegistry([first, second, changed])
    assert custom.list_all() == [changed, second]
    assert custom.get(first.id) == changed
    assert DataSourceRegistry().get(first.id) == first


def test_pinned_source_rows_follow_the_declared_order_and_field_types() -> None:
    for (
        source_id,
        name,
        url,
        markets,
        dimensions,
        tier,
        access,
        health,
    ) in UZI_SOURCE_ROWS:
        assert (
            isinstance(source_id, str)
            and isinstance(name, str)
            and isinstance(url, str)
        )
        assert isinstance(markets, tuple) and all(
            isinstance(market, str) for market in markets
        )
        assert isinstance(dimensions, tuple) and all(
            isinstance(dim, str) for dim in dimensions
        )
        assert isinstance(tier, int) and tier in {1, 2, 3}
        assert isinstance(access, str)
        assert health in {
            "known_good",
            "flaky",
            "blocked_often",
            "needs_browser",
            "unknown",
        }
