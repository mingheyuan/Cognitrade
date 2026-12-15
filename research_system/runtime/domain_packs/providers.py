"""Interfaces supplied by the installed finance domain."""

from __future__ import annotations

from collections.abc import Callable, Iterable, Mapping
from contextlib import AbstractContextManager
from contextvars import ContextVar
from datetime import date, datetime
from pathlib import Path
from typing import TYPE_CHECKING, NotRequired, Protocol, TypedDict

if TYPE_CHECKING:
    from research_system.adapters.vendors.provider_registry import (
        VendorProviderRegistry,
    )
    from research_system.contracts.report_sources import NativeReportContent
    from research_system.runtime.platform.settings import Settings


class Cancellation(Protocol):
    def is_set(self) -> bool: ...


class SnapshotCollector(Protocol):
    def __call__(
        self,
        *,
        query: str,
        symbols: Iterable[str],
        snapshot_types: Iterable[str],
        sector: str | None = ...,
        cancellation: Cancellation | None = ...,
        cache_root: Path | None = ...,
        research_profile: str | None = ...,
        max_workers: int | None = ...,
        provider_registry: VendorProviderRegistry | None = ...,
        progress_callback: Callable[[dict[str, object]], None] | None = ...,
        uzi_root_route: bool = ...,
        uzi_root_route_mode: str = ...,
        no_resume: bool = ...,
        as_of_date: date | None = ...,
        cutoff_at: datetime | None = ...,
        fixed_basic_by_symbol: Mapping[str, dict[str, object]] | None = ...,
        fixed_materials_by_symbol: Mapping[str, dict[str, object]] | None = ...,
    ) -> list[dict[str, object]]: ...


class CatalogResolution(Protocol):
    @property
    def matches(self) -> list[dict[str, object]]: ...

    @property
    def source(self) -> str: ...

    @property
    def ambiguous_terms(self) -> list[str]: ...


class FundResolution(CatalogResolution, Protocol):
    @property
    def fund_codes(self) -> list[str]: ...

    @property
    def provider_error(self) -> str | None: ...


class SecurityResolution(CatalogResolution, Protocol):
    @property
    def symbols(self) -> list[str]: ...


class FundMaster(Protocol):
    def resolve(
        self, query: str, *, supplied_codes: Iterable[object] = ..., allow_network: bool = ...
    ) -> FundResolution: ...


class SecurityMaster(Protocol):
    @property
    def aliases(self) -> Mapping[str, str]: ...

    def resolve(
        self, query: str, *, supplied_symbols: Iterable[object] = ..., allow_network: bool = ...
    ) -> SecurityResolution: ...

    def rows(self) -> list[dict[str, object]]: ...


class Methodology(Protocol):
    UZI_REPORT_VERSION: str
    UZI_SOURCE_COMMIT: str


class PublicationProvider(Methodology, Protocol):
    def prompt_contract(self) -> dict[str, object]: ...


class HoldingReports(Protocol):
    @property
    def FundHoldingReportError(self) -> type[ValueError]: ...

    @property
    def FundSnapshotUnavailableError(self) -> type[ValueError]: ...

    @property
    def FundCandidateUnavailableError(self) -> type[ValueError]: ...

    @property
    def FundTypeUnsupportedError(self) -> type[ValueError]: ...

    @property
    def StaleHoldingsConfirmationRequired(self) -> type[ValueError]: ...

    def freeze_fund_holdings(
        self,
        artifacts: Iterable[dict[str, object]],
        *,
        fund_code: str,
        source_artifact_id: str | None = ...,
        now: datetime | date | None = ...,
        top_n: int = ...,
    ) -> dict[str, object]: ...

    def require_stale_confirmation(
        self, frozen: dict[str, object], *, confirmed: bool,
    ) -> None: ...


class RenderedReport(Protocol):
    @property
    def html(self) -> str: ...

    @property
    def filename_stem(self) -> str: ...

    @property
    def symbol(self) -> str: ...

    @property
    def source_artifact_ids(self) -> tuple[str, ...]: ...


class ReportRenderer(Protocol):
    @property
    def ReportArtifactMissingError(self) -> type[ValueError]: ...

    @property
    def ReportImageUnavailableError(self) -> type[RuntimeError]: ...

    @property
    def ReportPdfUnavailableError(self) -> type[RuntimeError]: ...

    def render_uzi_native_html(
        self, artifacts: Iterable[dict[str, object]], *, run_id: str, symbol: str | None = ...,
    ) -> RenderedReport: ...

    def render_uzi_native_one_liner(
        self, artifacts: Iterable[dict[str, object]], *, report_locator: str,
    ) -> tuple[str, str]: ...

    def render_uzi_native_pdf(self, html_document: str) -> bytes: ...

    def render_uzi_native_image(self, html_document: str, *, selector: str) -> bytes: ...


class ReportRecovery(Protocol):
    def content_hash(self, value: object) -> str: ...

    def recovery_content_hash(self, value: object) -> str: ...

    def recovery_issue_signature(self, issues: list[dict[str, object]]) -> tuple[object, ...]: ...

    def native_recovery(
        self, content: dict[str, object] | NativeReportContent, *, run_status: str = ...,
    ) -> dict[str, object]: ...


class DraftRecovery(Protocol):
    def recover_uzi_draft_snapshots(
        self,
        snapshots: list[dict[str, object]],
        *,
        query: str,
        symbols: Iterable[str],
        profile: str | None,
        settings: Settings,
        cancellation: Cancellation | None = ...,
    ) -> dict[str, object]: ...


class SearchReceipt(TypedDict):
    scope_id: str
    scope: str
    cap: int
    used: int
    skipped: int


class SearchBudget(Protocol):
    def normalize_search_budget(self, receipt: Mapping[str, object]) -> SearchReceipt: ...


class Postfetch(Protocol):
    VERSION: str

    def recover_snapshot_postfetch(
        self,
        snapshots: list[dict[str, object]],
        *,
        symbols: Iterable[str],
        profile: str,
        settings: Settings,
        cancellation: Cancellation | None = ...,
        deadline_at: float | None = ...,
        qualitative: bool = ...,
        browser: bool = ...,
        sources: object = ...,
        force_browser: bool = ...,
        active_browser: bool = ...,
        collection_search_budgets: Mapping[str, Mapping[str, object]] | None = ...,
    ) -> dict[str, object]: ...


class FundSnapshot(Protocol):
    def run(
        self,
        *,
        query: str,
        fund_codes: list[str] | None = ...,
        fund_category: str | None = ...,
        candidate_pool_size: int = ...,
        investment_cycle: str,
    ) -> dict[str, object]: ...

    def run_holdings_as_of(
        self,
        *,
        fund_code: str,
        as_of_date: date,
        query: str | None = ...,
        investment_cycle: str = ...,
        cancellation: Cancellation | None = ...,
    ) -> dict[str, object]: ...


class FundSnapshots(Protocol):
    @property
    def FundSnapshotSkill(self) -> type[FundSnapshot]: ...


class NativeRuntime(Methodology, Protocol):
    @property
    def UZI_ENVIRONMENT_LOCK(self) -> AbstractContextManager[object]: ...

    def Uzi392FetcherRuntime(self, *, workspace_root: Path) -> object: ...


class NativeSources(Protocol):
    @property
    def SOURCE_DEADLINE(self) -> ContextVar[float | None]: ...

    def bounded_enrichment(
        self, fallback: Callable[[], object], *, timeout: float | None,
    ) -> Mapping[str, object]: ...

    def merge_native_missing(
        self, preferred: dict[str, object], native: object,
    ) -> dict[str, object]: ...


class SourcePolicy(Protocol):
    def source_policy_cache_key(self) -> str | None: ...


class CapitalFlowSnapshot(Protocol):
    def run(
        self, *, query: str, symbol: str | None = ..., as_of_date: date | None = ...,
        cutoff_at: datetime | None = ...,
    ) -> dict[str, object]: ...


class LhbSnapshot(Protocol):
    def run(
        self, *, query: str, symbol: str | None = ..., as_of_date: date | None = ...,
        cutoff_at: datetime | None = ...,
        dependencies: dict[str, dict[str, object]] | None = ...,
    ) -> dict[str, object]: ...


class HistoricalMaterialCheck(Protocol):
    def __call__(self, row: dict[str, object], *, as_of_date: date) -> bool: ...


MaterialContracts = tuple[tuple[str, str], ...]
SeatMatcher = Callable[[list[dict[str, object]]], dict[str, list[dict[str, object]]]]
HistoricalProjection = Callable[[str, Mapping[str, object]], dict[str, object]]
CapitalFlowFactory = Callable[["VendorProviderRegistry"], CapitalFlowSnapshot]
LhbFactory = Callable[["VendorProviderRegistry"], LhbSnapshot]


class DimensionSkills(Protocol):
    @property
    def match_youzi_seats(self) -> SeatMatcher: ...

    @property
    def industry_materials(self) -> Mapping[str, MaterialContracts]: ...

    @property
    def material_contracts(self) -> Callable[[str], MaterialContracts]: ...

    @property
    def historical_material_row_safe(self) -> HistoricalMaterialCheck: ...

    @property
    def parse_historical_facts(self) -> HistoricalProjection: ...

    @property
    def capital_flow(self) -> CapitalFlowFactory: ...

    @property
    def lhb(self) -> LhbFactory: ...


class BonusSelection(TypedDict):
    present: bool
    reason: str
    snapshot_ids: list[str | None]
    value: NotRequired[object]


class BonusInputs(Protocol):
    @property
    def BONUS_OWNERS(self) -> Mapping[str, str]: ...

    def read_owner_observation(
        self, row: Mapping[str, object], key: str,
    ) -> BonusSelection | None: ...

    def select_bonus_inputs(
        self, rows: list[dict[str, object]],
    ) -> dict[str, BonusSelection]: ...


class NativeMethods(Protocol):
    def build_uzi_raw(
        self, snapshot_rows: list[dict[str, object]], symbol: str,
    ) -> dict[str, object]: ...


class UziAnalysisProvider(NativeMethods, Protocol):
    def prepare_native_computation(
        self, raw: dict[str, object], *, profile: str, school: str | None,
    ) -> dict[str, object]: ...


class NativeSynthesis(Protocol):
    def __call__(
        self,
        raw: dict[str, object],
        dimensions: dict[str, object],
        panel: dict[str, object],
        *,
        agent_analysis: dict[str, object] | None,
        profile: str,
        school: str | None,
        auxiliary_input: dict[str, object] | None = ...,
        auxiliary_diagnostics: dict[str, object] | None = ...,
    ) -> tuple[dict[str, object], dict[str, object]]: ...


class FinanceProvider(Protocol):
    @property
    def analysis(self) -> UziAnalysisProvider: ...

    @property
    def native_methods(self) -> NativeMethods: ...

    @property
    def bonus_inputs(self) -> BonusInputs: ...

    dimensions: DimensionSkills

    @property
    def synthesize_native(self) -> NativeSynthesis: ...

    @property
    def native_sources(self) -> NativeSources: ...

    @property
    def source_policy(self) -> SourcePolicy: ...

    @property
    def draft_recovery(self) -> DraftRecovery: ...

    @property
    def postfetch(self) -> Postfetch: ...

    @property
    def search_budget(self) -> SearchBudget: ...

    @property
    def fund_snapshots(self) -> FundSnapshots: ...

    @property
    def report_recovery(self) -> ReportRecovery: ...

    @property
    def holdings(self) -> HoldingReports: ...

    @property
    def renderer(self) -> ReportRenderer: ...

    @property
    def collect_snapshots(self) -> SnapshotCollector: ...

    @property
    def fund_master(self) -> type[FundMaster]: ...

    @property
    def security_master(self) -> type[SecurityMaster]: ...

    @property
    def methodology(self) -> NativeRuntime: ...

    @property
    def publication(self) -> PublicationProvider: ...
