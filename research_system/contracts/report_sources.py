"""Report evidence used by recovery, repair and factor readers."""
from __future__ import annotations

from collections.abc import Mapping

from pydantic import Field

from .stored_json import StoredRecord, VersionedDocument


class RecoveryAttempt(StoredRecord):
    exhausted_reason: str | None = None


class FailureOwner(StoredRecord):
    failure_records: list[dict[str, object]] = Field(default_factory=list)


class ReviewIssue(FailureOwner):
    severity: str | None = None
    category: str | None = None
    dim: str | None = None
    evidence: object = None


class NativeReview(StoredRecord):
    issues: list[ReviewIssue] = Field(default_factory=list)
    execution_status: FailureOwner | None = None


class QualitativeEvidence(StoredRecord):
    # A lead still needs ResearchDocumentRequest validation before it can become a request.
    pending_evidence: list[dict[str, object]] = Field(default_factory=list)
    input_gaps: list[str] = Field(default_factory=list)
    errors: list[str] = Field(default_factory=list)


class NativeReportResult(StoredRecord):
    symbol: str | None = None
    raw: dict[str, object] | None = None
    synthesis: dict[str, object] | None = None
    self_review: NativeReview | None = None
    qualitative_execution: QualitativeEvidence | None = None
    recovery_history: list[RecoveryAttempt] | None = None

    def parse_missing_original(self, dimension: str) -> bool:
        # The vendor raw object participates verbatim in recovery hashes.
        dimensions = self.raw.get("dimensions") if self.raw is not None else None
        marker = dimensions.get(dimension) if isinstance(dimensions, Mapping) else None
        observation = marker.get("_market_data_observation") if isinstance(marker, Mapping) else None
        return (
            isinstance(observation, Mapping)
            and observation.get("reason_code") == "native_empty_input_not_retained"
        )


class NativeReportContent(StoredRecord):
    """A live analysis and a stored node share the same review evidence."""

    source_commit: str | None = None
    profile: str | None = None
    report_allowed: bool | None = None
    results: list[NativeReportResult] = Field(default_factory=list)
    recovery_history: list[RecoveryAttempt] = Field(default_factory=list)

    @property
    def qualitative_stages(self) -> list[QualitativeEvidence]:
        return [result.qualitative_execution for result in self.results if result.qualitative_execution is not None]

    @property
    def recovery_stalled(self) -> bool:
        # A result's own empty history supersedes exhaustion recorded by a previous run.
        histories = [row.recovery_history for row in self.results if row.recovery_history is not None]
        return any(
            rows and rows[-1].exhausted_reason == "unchanged_recovery_state_after_recompute"
            for rows in histories or [self.recovery_history]
        )


class HoldingReportSource(NativeReportContent, VersionedDocument):
    # A missing key identifies an old direct artifact. Explicit null denotes missing lineage.
    canonical_artifact_id: str | None = None
    canonical_content_hash: str | None = None
    context_link_artifact_id: str | None = None
    supported: bool = True
    critical_count: int | float | str | None = None
    uzi_overall_score: int | float | str | None = None
    overall_score: int | float | str | None = None
    synthesis: dict[str, object] | None = None
    dimensions: dict[str, object] | None = None
    panel: dict[str, object] | None = None
    reference_price_evidence: dict[str, object] | None = None
    disclosure_age_days: int | str | None = None
    is_fund_of_funds: bool | None = None
    holding_source: str | None = None

    @property
    def has_canonical_reference(self) -> bool:
        return bool({"canonical_artifact_id", "canonical_content_hash"} & self.model_fields_set)
