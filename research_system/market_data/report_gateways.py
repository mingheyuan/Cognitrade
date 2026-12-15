"""Interfaces for the report database and the narrower embedded report gateways."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from datetime import date
from typing import Any, Protocol, runtime_checkable


@runtime_checkable
class ConfiguredDatabase(Protocol):
    database_url: str


@runtime_checkable
class RuntimeSettingsSource(Protocol):
    runtime_settings: object


@runtime_checkable
class ExchangeTimezoneSource(Protocol):
    default_exchange_timezone: str


@runtime_checkable
class FundManifestWriter(Protocol):
    def freeze_fund_report_manifest(
        self,
        *,
        fund_code: str,
        as_of_date: date,
        tenant_id: str | None,
        user_id: str | None,
        workflow_pins: Mapping[str, Any],
        context: Mapping[str, Any],
        fund_bundle_id: str | None = None,
    ) -> Mapping[str, Any]: ...


@runtime_checkable
class FundParentResolver(Protocol):
    def resolve_fund_report_parent(
        self,
        *,
        fund_code: str,
        as_of_date: date,
        fund_bundle_id: str | None = None,
        tenant_id: str | None = None,
        user_id: str | None = None,
    ) -> Mapping[str, Any]: ...


@runtime_checkable
class ManifestReader(Protocol):
    def load_frozen_report_manifest(
        self, *, manifest_id: str, manifest_hash: str, tenant_id: str | None, user_id: str | None
    ) -> Mapping[str, Any]: ...


@runtime_checkable
class ScopedManifestReader(Protocol):
    def load_frozen_report_manifest_items(
        self,
        *,
        manifest_id: str,
        manifest_hash: str,
        tenant_id: str | None,
        user_id: str | None,
        symbols: Sequence[str],
    ) -> Mapping[str, Any]: ...


@runtime_checkable
class ManifestReferenceValidator(Protocol):
    def validate_frozen_report_manifest_reference(
        self,
        *,
        manifest_id: str,
        manifest_hash: str,
        tenant_id: str | None,
        user_id: str | None,
        symbols: Sequence[str] | None = None,
    ) -> Mapping[str, Any]: ...


@runtime_checkable
class FundReferenceValidator(Protocol):
    def validate_fund_report_manifest_reference(
        self,
        *,
        manifest_id: str,
        manifest_hash: str,
        fund_code: str,
        expected_symbols: Sequence[str],
        tenant_id: str | None,
        user_id: str | None,
    ) -> Mapping[str, Any]: ...


@runtime_checkable
class ManifestEditor(Protocol):
    def revise_report_manifest(
        self,
        *,
        manifest_id: str,
        manifest_hash: str,
        symbols: Sequence[str],
        tenant_id: str | None,
        user_id: str | None,
    ) -> Mapping[str, Any]: ...


class ManifestGateway(
    ManifestReader,
    ScopedManifestReader,
    FundManifestWriter,
    FundParentResolver,
    ManifestReferenceValidator,
    FundReferenceValidator,
    ManifestEditor,
    RuntimeSettingsSource,
    ExchangeTimezoneSource,
    Protocol,
):
    """The database-backed gateway supplies the complete set of report operations."""

    def freeze_report_manifest(
        self,
        *,
        symbols: Sequence[str],
        as_of_date: date,
        tenant_id: str | None,
        user_id: str | None,
        workflow_pins: Mapping[str, Any],
        context: Mapping[str, Any],
    ) -> Mapping[str, Any]: ...
