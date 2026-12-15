from typing import NoReturn

from domain_packs.finance_ashare.fund_master import FundResolution, FundSecurityMaster
from domain_packs.finance_ashare.skills.fund_snapshot import skill
from domain_packs.finance_ashare.tools import fund_master


def test_skill_and_tools_use_one_catalog_and_resolution_type() -> None:
    assert (
        type(skill.FundSnapshotSkill().fund_master)
        is fund_master.FundSecurityMaster
        is FundSecurityMaster
    )
    assert fund_master.FundResolution is FundResolution


def test_catalog_distinguishes_unavailable_and_disabled() -> None:
    def unavailable() -> NoReturn:
        raise TimeoutError("fixture")

    master = FundSecurityMaster(catalog_loader=unavailable)
    assert (
        master.resolve("020464", allow_network=False).source == "fund_catalog_disabled"
    )
    assert master.resolve("020464").provider_error == "TimeoutError"


def test_shared_catalog_preserves_name_ambiguity_and_supplied_codes() -> None:
    rows = [
        {"基金代码": "000001", "基金简称": "同名混合"},
        {"基金代码": "000002", "基金简称": "同名混合"},
    ]
    result = FundSecurityMaster(catalog_loader=lambda: rows).resolve(
        "同名混合", supplied_codes=["000001"]
    )
    assert result.fund_codes == ["000001"]
    assert result.ambiguous_terms == ["同名混合"]
    assert result.matches[0]["fund_code"] == "000001"
