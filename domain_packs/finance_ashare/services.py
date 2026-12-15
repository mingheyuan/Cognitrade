"""Bind the A-share implementation to the runtime's finance interfaces."""

from research_system.runtime.domain_packs.providers import (
    FinanceProvider,
    FundMaster,
    HoldingReports,
    Methodology,
    PublicationProvider,
    ReportRecovery,
    ReportRenderer,
    SecurityMaster,
    SnapshotCollector,
)


class AShareServices(FinanceProvider):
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
