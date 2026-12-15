"""Bind the A-share implementation to the runtime's finance interfaces."""

from collections.abc import Callable, Mapping

from research_system.runtime.domain_packs.providers import (
    BonusInputs,
    CapitalFlowFactory,
    DimensionSkills,
    DraftRecovery,
    FinanceProvider,
    FundMaster,
    FundSnapshots,
    HistoricalMaterialCheck,
    HistoricalProjection,
    HoldingReports,
    LhbFactory,
    MaterialContracts,
    NativeMethods,
    NativeRuntime,
    NativeSources,
    NativeSynthesis,
    Postfetch,
    PublicationProvider,
    ReportRecovery,
    ReportRenderer,
    SearchBudget,
    SeatMatcher,
    SecurityMaster,
    SnapshotCollector,
    SourcePolicy,
    UziAnalysisProvider,
)


class AShareDimensions(DimensionSkills):
    @property
    def match_youzi_seats(self) -> SeatMatcher:
        from .subagents.uzi_panel_context import match_youzi_seats

        return match_youzi_seats

    @property
    def industry_materials(self) -> Mapping[str, MaterialContracts]:
        from .skills.uzi_source_snapshot.skill import UZI_INDUSTRY_MATERIALS

        return UZI_INDUSTRY_MATERIALS

    @property
    def material_contracts(self) -> Callable[[str], MaterialContracts]:
        from .skills.uzi_source_snapshot.skill import UziSourceSnapshotSkill

        return UziSourceSnapshotSkill._material_contracts

    @property
    def historical_material_row_safe(self) -> HistoricalMaterialCheck:
        from .skills.uzi_source_snapshot.skill import UziSourceSnapshotSkill

        return UziSourceSnapshotSkill._historical_material_row_safe

    @property
    def parse_historical_facts(self) -> HistoricalProjection:
        from .tools.snapshots.pit import parse_historical_facts

        return parse_historical_facts

    @property
    def capital_flow(self) -> CapitalFlowFactory:
        from .skills.capital_flow_snapshot.skill import CapitalFlowSnapshotSkill

        return CapitalFlowSnapshotSkill

    @property
    def lhb(self) -> LhbFactory:
        from .skills.lhb_snapshot.skill import LHBSnapshotSkill

        return LHBSnapshotSkill


class AShareServices(FinanceProvider):
    @property
    def analysis(self) -> UziAnalysisProvider:
        from .subagents import uzi_392_analysis

        return uzi_392_analysis

    @property
    def native_methods(self) -> NativeMethods:
        from .subagents import uzi_392_native_methods

        return uzi_392_native_methods

    @property
    def bonus_inputs(self) -> BonusInputs:
        from .subagents import uzi_bonus_inputs

        return uzi_bonus_inputs

    dimensions: DimensionSkills = AShareDimensions()

    @property
    def synthesize_native(self) -> NativeSynthesis:
        from .subagents import uzi_392_analysis

        return uzi_392_analysis._synthesize_native

    @property
    def native_sources(self) -> NativeSources:
        from . import native_sources

        return native_sources

    @property
    def source_policy(self) -> SourcePolicy:
        from .vendor.uzi_3_9_2 import source_priority

        return source_priority

    @property
    def draft_recovery(self) -> DraftRecovery:
        from .tools import uzi_data_recovery

        return uzi_data_recovery

    @property
    def postfetch(self) -> Postfetch:
        from .tools import uzi_native_postfetch

        return uzi_native_postfetch

    @property
    def search_budget(self) -> SearchBudget:
        from .vendor.uzi_3_9_2 import search_budget

        return search_budget

    @property
    def fund_snapshots(self) -> FundSnapshots:
        from .skills.fund_snapshot import skill

        return skill

    @property
    def report_recovery(self) -> ReportRecovery:
        from .subagents import uzi_recovery

        return uzi_recovery

    @property
    def holdings(self) -> HoldingReports:
        from . import holding_reports

        return holding_reports

    @property
    def renderer(self) -> ReportRenderer:
        from . import reporting

        return reporting

    @property
    def collect_snapshots(self) -> SnapshotCollector:
        from .tools.snapshot_collector import collect_snapshots

        return collect_snapshots

    @property
    def fund_master(self) -> type[FundMaster]:
        from .tools.fund_master import FundSecurityMaster

        return FundSecurityMaster

    @property
    def security_master(self) -> type[SecurityMaster]:
        from .tools.security_master import AShareSecurityMaster

        return AShareSecurityMaster

    @property
    def methodology(self) -> NativeRuntime:
        from .vendor.uzi_3_9_2 import runtime

        return runtime

    @property
    def publication(self) -> PublicationProvider:
        from . import prompt_contract

        return prompt_contract
