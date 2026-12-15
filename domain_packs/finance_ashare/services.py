"""Bind the A-share implementation to the runtime's finance interfaces."""

from research_system.runtime.domain_packs.providers import (
    DraftRecovery,
    FinanceProvider,
    FundMaster,
    FundSnapshots,
    HoldingReports,
    Methodology,
    Postfetch,
    PublicationProvider,
    ReportRecovery,
    ReportRenderer,
    SearchBudget,
    SecurityMaster,
    SnapshotCollector,
)


class AShareServices(FinanceProvider):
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
    def methodology(self) -> Methodology:
        from .vendor.uzi_3_9_2 import runtime

        return runtime

    @property
    def publication(self) -> PublicationProvider:
        from . import prompt_contract

        return prompt_contract
