"""Database JSON with independent storage and public representations."""
from __future__ import annotations

from collections.abc import Mapping
from typing import Literal, Self

from pydantic import BaseModel, ConfigDict


class StoredRecord(BaseModel):
    # Old jobs can include independent diagnostics that must survive a retry.
    model_config = ConfigDict(strict=True, extra="allow", hide_input_in_errors=True)


class VersionedDocument(StoredRecord):
    schema_version: Literal["1"] = "1"

    @classmethod
    def from_db(cls, raw: object) -> Self:
        if isinstance(raw, Mapping) and "schema_version" not in raw:
            return cls.parse_legacy_v0(raw)
        return cls.model_validate(raw)

    @classmethod
    def parse_legacy_v0(cls, raw: Mapping[str, object]) -> Self:
        return cls.model_validate({**raw, "schema_version": "1"})

    def public_payload(self) -> dict[str, object]:
        # In the API an omitted field and an explicit null have different meanings.
        return self.model_dump(mode="json", exclude_unset=True, exclude={"schema_version"})

    def to_db(self) -> dict[str, object]:
        return {"schema_version": self.schema_version, **self.public_payload()}
