"""Typed report job records. Only stored JSON carries the record version."""
from __future__ import annotations

from typing import Literal, NotRequired, TypedDict

from pydantic import BaseModel, ConfigDict, Field, JsonValue

from .stored_json import StoredRecord, VersionedDocument


class ManifestReference(StoredRecord):
    manifest_id: str
    manifest_hash: str


class BatchWindow(TypedDict):
    dates: list[str]
    research_profile: NotRequired[str | None]


class ReportJobRequest(VersionedDocument):
    assignment_id: str
    dates: list[str]
    strategy_version_id: str | None = None
    strategy_content_hash: str | None = None
    fund_code: str | None = None
    fund_name: str | None = None
    start_date: str | None = None
    end_date: str | None = None
    source_run_id: str | None = None
    fund_bundle_id: str | None = None
    fund_bundle_ids: dict[str, str] = Field(default_factory=dict)
    effective_date_policy: Literal["live_cutoff", "backfill_next_trading_day"] = "live_cutoff"
    manual: bool | None = None
    top_n: int | None = None
    research_profile: str | None = None
    pin_set_hash: str | None = None
    retry: bool = False
    # None retains the original selection. An explicit empty selection is different.
    retry_symbols: list[str] | None = None
    full_rerun: bool = False
    refresh_inputs: bool = False
    input_revisions: dict[str, ManifestReference] = Field(default_factory=dict)
    retry_requested_at: str | None = None


class ReportDayOutcome(StoredRecord):
    status: str
    report_set_id: str
    coverage: int | float


class ReportJobError(StoredRecord):
    as_of_date: str | None
    type: str
    message: str
    failure_reason_code: str | None = None


class ReportStageFields(BaseModel):
    """Only these live worker fields are copied into the persisted progress."""
    model_config = ConfigDict(strict=True, extra="ignore", hide_input_in_errors=True)

    request_phase: str | None = None
    request_timing: dict[str, JsonValue] | None = None
    progress_scope: str | None = None
    workflow_phase: str | None = None
    workflow_completed_stages: int | None = None
    workflow_total_stages: int | None = None


class ReportJobProgress(ReportStageFields, VersionedDocument):
    total: int | None = None
    completed: int | None = None
    failed: int | None = None
    current_date: str | None = None
    report_set_ids: list[str] = Field(default_factory=list)
    batches: dict[str, str] = Field(default_factory=dict)
    report_outcomes: dict[str, ReportDayOutcome] = Field(default_factory=dict)
    errors: list[ReportJobError] = Field(default_factory=list)
    failed_symbols: list[str] = Field(default_factory=list)
    retry_history: list[dict[str, JsonValue]] = Field(default_factory=list)
    complete_report_days: int | None = None
    partial_report_days: int | None = None
    blocked_report_days: int | None = None
    current_stage: str | None = None
    current_action: str | None = None
    holding_completed: int | None = None
    holding_total: int | None = None
    persistence_seconds: int | float | None = None
    render_status: str | None = None
    cache_hit_count: int | None = None
    cache_reason: str | None = None
    cancellation_error: str | None = None
    observation_error: str | None = None

    def store_batch_observation(
        self, stage: ReportStageFields, *, persistence_seconds: float | None, cancellation_error: str | None,
    ) -> dict[str, object]:
        # Each new observation replaces ephemeral fields without clearing sibling reports.
        payload = self.to_db()
        for name in ReportStageFields.model_fields:
            payload.pop(name, None)
        payload.update(stage.model_dump(mode="json", exclude_unset=True))
        if persistence_seconds is None:
            payload.pop("persistence_seconds", None)
        else:
            payload["persistence_seconds"] = persistence_seconds
        if cancellation_error:
            payload["cancellation_error"] = cancellation_error
        else:
            payload.pop("cancellation_error", None)
        return payload
