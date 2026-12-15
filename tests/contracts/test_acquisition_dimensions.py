from research_system.adapters.vendors.data_source_registry import DataSourceRegistry
from research_system.contracts.dimensions import ACQUISITION_DIMENSIONS, SNAPSHOT_TYPES
from research_system.market_data.dimension_contracts import (
    DEFAULT_DIMENSION_CONTRACTS,
    LEGACY_DIMENSION_CONTRACTS,
)


def test_each_contract_version_preserves_acquisition_order() -> None:
    assert len(ACQUISITION_DIMENSIONS) == 22
    assert ACQUISITION_DIMENSIONS[19:] == (
        "19_contests",
        "6_fund_holders",
        "similar_stocks",
    )
    for contracts in LEGACY_DIMENSION_CONTRACTS, DEFAULT_DIMENSION_CONTRACTS:
        assert tuple(item.dimension for item in contracts) == ACQUISITION_DIMENSIONS
        for ordinal, contract in enumerate(contracts):
            assert contract.ordinal == ordinal
            assert contract.snapshot_type == SNAPSHOT_TYPES[contract.dimension]


def test_provider_catalog_omits_only_contests_and_keeps_the_order() -> None:
    sources = DataSourceRegistry()
    for source_id in ("tushare_proxy", "tushare"):
        source = sources.get(source_id)
        assert source is not None
        assert source.dims == tuple(
            item.snapshot_type
            for item in DEFAULT_DIMENSION_CONTRACTS
            if item.dimension != "19_contests"
        )
