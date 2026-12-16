"""Inputs supplied to report orchestration after a fund disclosure is selected."""

from __future__ import annotations

from abc import ABC, abstractmethod
from collections.abc import Iterable
from datetime import date
from typing import Any, Protocol, TypedDict


class FundInputs(TypedDict):
    frozen: dict[str, Any]
    fund_payload: dict[str, Any]


class FundInputResolver(Protocol):
    @abstractmethod
    def resolve_fund_input(
        self,
        *,
        fund_code: str,
        as_of_date: date,
        fund_bundle_id: str | None,
        user_id: str | None,
        tenant_id: str | None,
    ) -> FundInputs | None: ...


class HoldingReportInputs(FundInputResolver, ABC):
    """Explicit implementations provide all input operations without probing a plugin."""

    @abstractmethod
    def _has_fund_report_lineage(self) -> bool: ...

    @abstractmethod
    def frozen_report_manifest(
        self,
        batch_id: str,
        *,
        user_id: str | None,
        tenant_id: str | None,
    ) -> dict[str, object] | None: ...

    @abstractmethod
    def freeze_report_inputs(
        self,
        symbols: Iterable[str],
        *,
        as_of_date: date,
        profile: str,
        pin_set_hash: str,
        user_id: str | None,
        tenant_id: str | None,
        context: dict[str, object],
    ) -> dict[str, object] | None: ...

    @abstractmethod
    def revise_report_inputs(
        self,
        batch_id: str,
        *,
        symbols: list[str],
        user_id: str | None,
        tenant_id: str | None,
    ) -> dict[str, object]: ...


def has_fund_report_lineage(service: object) -> bool:
    # The database binding can arrive after service construction. An injected
    # run-only provider can omit the lineage hook for its entire lifetime.
    if isinstance(service, HoldingReportInputs):
        check = service._has_fund_report_lineage
    else:
        check = getattr(service, "_has_fund_report_lineage", lambda: False)
    return bool(check())
