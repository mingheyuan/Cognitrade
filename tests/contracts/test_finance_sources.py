from research_system.adapters.vendors.provider_registry import VendorProviderRegistry
from research_system.contracts import finance_sources
from research_system.contracts.finance_sources import FinanceSources
from research_system.runtime import finance
from research_system.runtime.domain_packs import providers


def test_registered_provider_exposes_the_shared_source_interface() -> None:
    source: FinanceSources[VendorProviderRegistry] = finance
    assert source.dimensions is finance.dimensions
    assert source.native_sources is finance.native_sources
    assert source.source_policy is finance.source_policy
    assert source.methodology is finance.methodology


def test_runtime_preserves_source_contract_exports() -> None:
    assert providers.Methodology is finance_sources.Methodology
    assert providers.HistoricalMaterialCheck is finance_sources.HistoricalMaterialCheck
    assert providers.NativeSources is finance_sources.NativeSources
    assert providers.NativeRuntime is finance_sources.NativeRuntime
    assert providers.SourcePolicy is finance_sources.SourcePolicy
