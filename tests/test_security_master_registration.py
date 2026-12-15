"""Both catalog constructors stay pack-owned and retain the offline lookup path."""

from pathlib import Path

from domain_packs.finance_ashare.tools.fund_master import FundSecurityMaster
from domain_packs.finance_ashare.tools.security_master import AShareSecurityMaster
from research_system.api.finance_market_data_service import FinanceMarketDataService
from research_system.runtime import finance


def test_registered_catalogs_supply_the_original_api_defaults(tmp_path: Path) -> None:
    service = FinanceMarketDataService(cache_root=tmp_path)
    assert type(service.fund_master) is finance.fund_master is FundSecurityMaster
    assert type(service.security_master) is finance.security_master is AShareSecurityMaster


def test_offline_lookup_keeps_the_domain_policies() -> None:
    stock = finance.security_master().resolve("茅台", allow_network=False)
    fund = finance.fund_master().resolve("020464", supplied_codes=("020464",), allow_network=False)
    assert stock.symbols == ["600519"]
    assert fund.source == "fund_catalog_disabled"
    assert fund.fund_codes == []
