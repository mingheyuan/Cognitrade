"""Bind the A-share implementation to the runtime's finance interfaces."""

from research_system.runtime.domain_packs.providers import (
    FinanceProvider,
    FundMaster,
    Methodology,
    PublicationProvider,
    SecurityMaster,
    SnapshotCollector,
)


class AShareServices(FinanceProvider):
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
