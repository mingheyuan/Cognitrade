"""Requests and durable progress for equity and fund collection jobs."""
from __future__ import annotations

from typing import Literal

from pydantic import Field, JsonValue
from typing_extensions import TypedDict

from .stored_json import StoredRecord, VersionedDocument


class ResearchDocumentLink(TypedDict):
    dimension: str
    url: str


class CollectionJobRequest(VersionedDocument):
    # Pre-archive jobs can contain just the archive opt-in or a partial scope.
    symbols: list[str] = Field(default_factory=list)
    dimensions: list[str] = Field(default_factory=list)
    start_date: str | None = None
    end_date: str | None = None
    mode: str | None = None
    max_concurrency: int | None = None
    publish_when_complete: bool | None = None
    origin: str | None = None
    subscription_id: str | None = None
    parent_job_id: str | None = None
    include_research_archive: bool = False
    research_document_requests: list[ResearchDocumentLink] = Field(default_factory=list)
    as_of_date: str | None = None
    fund_code: str | None = None
    equity_dimensions: list[str] = Field(default_factory=list)
    asset_family: str | None = None
    top_n: int | None = None
    investment_cycle: str | None = None

    def equity_identity(self) -> dict[str, object]:
        # Idempotency compares normalized sets, independently of the storage version.
        return {
            **self.public_payload(),
            "symbols": sorted({symbol.strip().upper() for symbol in self.symbols if symbol.strip()}),
            "dimensions": sorted({key.strip() for key in self.dimensions if key.strip()}),
        }


class ProviderProgress(StoredRecord):
    as_of_date: str | None = None
    phase: str | None = None
    snapshot_type: str | None = None
    symbol: str | None = None
    scope_symbols: list[str] = Field(default_factory=list)
    activity_scope: str | None = None
    started_at: str | None = None
    elapsed_seconds: float | int | None = None
    completed: int | None = None
    total: int | None = None
    updated_at: str | None = None


class ArchiveProgress(StoredRecord):
    status: str | None = None
    deadline_exceeded: bool | None = None
    failed: int | None = None

    @property
    def failed_at_deadline(self) -> bool:
        return self.deadline_exceeded is True and self.failed is not None and self.failed > 0


CollectionStage = Literal[
    "research_archive", "native_postfetch", "research_enrichment", "company_profile_dependency_rebuild",
    "native_quant_auxiliary",
]


class CollectionJobProgress(VersionedDocument):
    completed: int | None = None
    total: int | None = None
    by_status: dict[str, int] = Field(default_factory=dict)
    child_complete: int | None = None
    child_total: int | None = None
    provider: ProviderProgress | None = None
    research_archive: ArchiveProgress | None = None
    native_postfetch: dict[str, JsonValue] | None = None
    research_enrichment: dict[str, JsonValue] | None = None
    company_profile_dependency_rebuild: dict[str, JsonValue] | None = None
    native_quant_auxiliary: dict[str, JsonValue] | None = None

    def record_stage(self, stage: CollectionStage, receipt: dict[str, JsonValue]) -> None:
        # Each stage owns only its receipt. The lease holder may have recorded provider
        # timing or a sibling receipt since this worker started.
        match stage:
            case "research_archive":
                self.research_archive = ArchiveProgress.model_validate(receipt)
            case "native_postfetch":
                self.native_postfetch = receipt
            case "research_enrichment":
                self.research_enrichment = receipt
            case "company_profile_dependency_rebuild":
                self.company_profile_dependency_rebuild = receipt
            case "native_quant_auxiliary":
                self.native_quant_auxiliary = receipt

    def equity_settlement(self, *, completed: int, total: int, by_status: dict[str, int]) -> CollectionJobProgress:
        # Task counters replace in-flight counts. Each research stage owns its receipt.
        settled = CollectionJobProgress(completed=completed, total=total, by_status=by_status)
        if self.provider is not None:
            settled.provider = self.provider
        if self.research_archive is not None:
            settled.research_archive = self.research_archive
        if self.native_postfetch is not None:
            settled.native_postfetch = self.native_postfetch
        if self.research_enrichment is not None:
            settled.research_enrichment = self.research_enrichment
        if self.company_profile_dependency_rebuild is not None:
            settled.company_profile_dependency_rebuild = self.company_profile_dependency_rebuild
        if self.native_quant_auxiliary is not None:
            settled.native_quant_auxiliary = self.native_quant_auxiliary
        return settled
