"""Interfaces supplied by the installed finance domain."""

from typing import Protocol


class Methodology(Protocol):
    UZI_REPORT_VERSION: str
    UZI_SOURCE_COMMIT: str


class PublicationProvider(Methodology, Protocol):
    def prompt_contract(self) -> dict[str, object]: ...


class FinanceProvider(Protocol):
    @property
    def methodology(self) -> Methodology: ...

    @property
    def publication(self) -> PublicationProvider: ...
