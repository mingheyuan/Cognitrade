"""Finance capabilities used by source adapters without the agent runtime."""

from __future__ import annotations

from collections.abc import Callable, Mapping
from contextlib import AbstractContextManager
from contextvars import ContextVar
from datetime import date, datetime
from pathlib import Path
from typing import Protocol, TypeVar

_Registry_contra = TypeVar("_Registry_contra", contravariant=True)


class Methodology(Protocol):
    UZI_REPORT_VERSION: str
    UZI_SOURCE_COMMIT: str


class NativeRuntime(Methodology, Protocol):
    @property
    def UZI_ENVIRONMENT_LOCK(self) -> AbstractContextManager[object]: ...

    def Uzi392FetcherRuntime(self, *, workspace_root: Path) -> object: ...


class NativeSources(Protocol):
    @property
    def SOURCE_DEADLINE(self) -> ContextVar[float | None]: ...

    def bounded_enrichment(
        self,
        fallback: Callable[[], object],
        *,
        timeout: float | None,
    ) -> Mapping[str, object]: ...

    def merge_native_missing(
        self,
        preferred: dict[str, object],
        native: object,
    ) -> dict[str, object]: ...


class SourcePolicy(Protocol):
    def source_policy_cache_key(self) -> str | None: ...


class CapitalFlowSnapshot(Protocol):
    def run(
        self,
        *,
        query: str,
        symbol: str | None = ...,
        as_of_date: date | None = ...,
        cutoff_at: datetime | None = ...,
    ) -> dict[str, object]: ...


class LhbSnapshot(Protocol):
    def run(
        self,
        *,
        query: str,
        symbol: str | None = ...,
        as_of_date: date | None = ...,
        cutoff_at: datetime | None = ...,
        dependencies: dict[str, dict[str, object]] | None = ...,
    ) -> dict[str, object]: ...


class HistoricalMaterialCheck(Protocol):
    def __call__(self, row: dict[str, object], *, as_of_date: date) -> bool: ...


MaterialContracts = tuple[tuple[str, str], ...]
SeatMatcher = Callable[[list[dict[str, object]]], dict[str, list[dict[str, object]]]]
HistoricalProjection = Callable[[str, Mapping[str, object]], dict[str, object]]


class DimensionSkills(Protocol[_Registry_contra]):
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
    def capital_flow(self) -> Callable[[_Registry_contra], CapitalFlowSnapshot]: ...

    @property
    def lhb(self) -> Callable[[_Registry_contra], LhbSnapshot]: ...


class FinanceSources(Protocol[_Registry_contra]):
    @property
    def dimensions(self) -> DimensionSkills[_Registry_contra]: ...

    @property
    def native_sources(self) -> NativeSources: ...

    @property
    def source_policy(self) -> SourcePolicy: ...

    @property
    def methodology(self) -> NativeRuntime: ...
