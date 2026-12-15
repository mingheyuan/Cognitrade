"""Preferred sources and native collection share projections and skill factories."""

from datetime import date

from domain_packs.finance_ashare.skills.capital_flow_snapshot.skill import (
    CapitalFlowSnapshotSkill,
)
from domain_packs.finance_ashare.skills.lhb_snapshot.skill import LHBSnapshotSkill
from domain_packs.finance_ashare.skills.uzi_source_snapshot.skill import (
    UZI_INDUSTRY_MATERIALS,
)
from domain_packs.finance_ashare.subagents.uzi_panel_context import match_youzi_seats
from domain_packs.finance_ashare.tools.snapshots.pit import parse_historical_facts
from research_system.runtime import finance


def test_registered_projection_and_provider_factories() -> None:
    dimensions = finance.dimensions
    assert dimensions.capital_flow is CapitalFlowSnapshotSkill
    assert dimensions.lhb is LHBSnapshotSkill
    assert dimensions.parse_historical_facts is parse_historical_facts
    assert dimensions.match_youzi_seats is match_youzi_seats


def test_contract_map_and_historical_evidence_are_distinct() -> None:
    dimensions = finance.dimensions
    assert dimensions.industry_materials is UZI_INDUSTRY_MATERIALS
    industry = next(iter(dimensions.industry_materials))
    assert dimensions.material_contracts(industry) == tuple(
        item for item in UZI_INDUSTRY_MATERIALS[industry] if item[1]
    )
    assert not dimensions.historical_material_row_safe(
        {"safe": True}, as_of_date=date(2026, 11, 30)
    )
