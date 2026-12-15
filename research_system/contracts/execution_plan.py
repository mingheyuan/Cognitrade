"""Immutable signal terms read by the report-condition ledger."""
from __future__ import annotations

from collections.abc import Mapping
from typing import Annotated, Literal, Self

from pydantic import Field, PlainValidator

from .stored_json import StoredRecord, VersionedDocument


def parse_plan_price(value: object) -> int | float:
    # Keep the signed JSON number unchanged. A bool or a native price label is not a quote.
    if type(value) is int or type(value) is float:
        return value
    raise ValueError("A normalized price must be a JSON number")


PlanPrice = Annotated[int | float, PlainValidator(parse_plan_price)]


class PlanPrices(StoredRecord):
    entry: PlanPrice | None = None
    stop: PlanPrice | None = None
    target: PlanPrice | None = None


class ExecutionPlan(VersionedDocument):
    subject_code: str | None = None
    source_report_set_id: str | None = None
    source_artifact_id: str | None = None
    source_content_hash: str | None = None
    source_field: str | None = None
    native_verdict: str | None = None
    prices: PlanPrices = Field(default_factory=PlanPrices)
    # Before the market-open mode was introduced, only the limit-style trigger existed.
    entry_price_mode: Literal["battle_plan_entry", "next_open_market"] = "battle_plan_entry"
    price_basis_verified: bool | None = None
    original_disclosed_weight_pct: int | float | None = None
    max_single_stock_pct: int | float | None = None
    entry_fraction: int | float | None = None
    executable: bool | None = None
    entry_permitted: bool | None = None
    errors: list[str] = Field(default_factory=list)
    suggested_collection: dict[str, object] | None = None

    @classmethod
    def parse_legacy_v0(cls, raw: Mapping[str, object]) -> Self:
        # An old plan may lack proof of the raw price basis. It must stay unverified.
        return cls.model_validate(raw)

    @classmethod
    def parse_optional(cls, value: object) -> Self | None:
        if value is None or isinstance(value, cls):
            return value
        return cls.from_db(value)

    def public_payload(self) -> dict[str, object]:
        # An explicitly recorded version is part of the signed plan.
        return self.model_dump(mode="json", exclude_unset=True)
