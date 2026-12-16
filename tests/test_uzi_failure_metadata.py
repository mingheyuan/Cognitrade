"""Regression coverage for safe and stable per-stage diagnostics."""

from types import SimpleNamespace
from typing import ClassVar

import pytest
from pydantic import BaseModel, ValidationError, field_validator

from domain_packs.finance_ashare.subagents.uzi_llm_support import (
    UziFactualEvidenceValidationError,
    UziQualitativeValidationError,
    collect_exception_chain,
    execution_failure_records,
    model_failure_record,
)


def test_cause_wins_over_context_and_cycles_stop_before_duplicate() -> None:
    outer = RuntimeError("provider_unavailable")
    inner = ConnectionResetError("closed")
    outer.__context__ = TimeoutError("cancelled")
    outer.__cause__ = inner
    inner.__cause__ = outer
    assert collect_exception_chain(outer) == [outer, inner]
    record = model_failure_record(outer, stage="evaluation")
    assert record["kind"] == "llm_provider_unavailable"
    assert record["provider_error_chain"] == ["builtins.ConnectionResetError"]


class ServerError(RuntimeError):
    status_code = 503
    body: ClassVar[dict[str, dict[str, str]]] = {
        "error": {"code": "server_overloaded", "type": "free form text"}
    }
    response = SimpleNamespace(headers={"x-request-id": "r-54", "Retry-After": "2.5"})


def test_inner_response_beats_legacy_text_and_only_safe_tokens_persist() -> None:
    error = RuntimeError("Error code: 429 {'code': 'insufficient_quota'}")
    error.__cause__ = ServerError("body not for export")
    assert model_failure_record(error, stage="research") == {
        "stage": "research",
        "kind": "llm_provider_unavailable",
        "error_type": "RuntimeError",
        "provider_status_code": 503,
        "provider_error_code": "server_overloaded",
        "provider_request_id": "r-54",
        "retry_after_seconds": 2.5,
        "provider_retryable": True,
    }


class Evidence(BaseModel):
    evidence: str

    @field_validator("evidence")
    @classmethod
    def require_url(cls, value: str) -> str:
        if not value:
            raise UziFactualEvidenceValidationError(missing_fields=("finding", "url"))
        return value


def test_group_and_schema_rejections_share_ordered_fields_and_codes() -> None:
    with pytest.raises(ValidationError) as error:
        Evidence(evidence="")
    group = UziQualitativeValidationError(
        field="dimensions",
        code="qualitative_dimension_membership_mismatch",
        detail="private",
    )
    group.__cause__ = error.value
    record = model_failure_record(group, stage="research")
    assert record["validation_fields"] == ["dimensions", "evidence"]
    assert record["validation_codes"] == ["value_error"]
    assert record["validation_reasons"] == [
        {"field": "dimensions", "code": "qualitative_dimension_membership_mismatch"},
        {
            "field": "evidence",
            "code": "qualitative_factual_evidence_incomplete",
            "missing_fields": ["url", "finding"],
        },
    ]


def test_legacy_error_list_omits_consequences_and_preserves_existing_rows() -> None:
    records = execution_failure_records(
        {
            "error": "missing_dimensions:2",
            "errors": ["cancelled", "missing_investor_ids:x"],
        },
        stage="first",
    )
    assert records == [
        {"stage": "first", "kind": "llm_cancelled", "error_type": "RuntimeError"}
    ]
    restored = execution_failure_records(
        {"failure_records": records, "error": "deadline"}, stage="second"
    )
    assert restored == records
    assert restored[0] is not records[0]
