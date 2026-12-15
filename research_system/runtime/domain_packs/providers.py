"""Interfaces supplied by the installed finance domain."""

from __future__ import annotations

from collections.abc import Callable, Iterable, Mapping
from datetime import date, datetime
from pathlib import Path
from typing import TYPE_CHECKING, Protocol

if TYPE_CHECKING:
    from research_system.adapters.vendors.provider_registry import (
        VendorProviderRegistry,
    )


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


class FinanceProvider(Protocol):
    @property
    def collect_snapshots(self) -> SnapshotCollector: ...

    @property
    def fund_master(self) -> type[FundMaster]: ...

    @property
    def security_master(self) -> type[SecurityMaster]: ...

    @property
    def methodology(self) -> Methodology: ...

    @property
    def publication(self) -> PublicationProvider: ...
