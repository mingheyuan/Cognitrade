"""Single-attempt provider requests, decoded results and transport failures."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any, Literal, Protocol

ProviderReason = Literal["no_data", "provider_unavailable", "rate_limited", "parse_failed"]
DataAvailability = Literal["available", ProviderReason]


@dataclass(frozen=True, slots=True)
class ProviderRequest:
    provider_id: str
    source_id: str
    chain_position: int


@dataclass(frozen=True, slots=True)
class ProviderResult:
    request: ProviderRequest
    facts: Mapping[str, Any]


class ProviderError(RuntimeError):
    """An operational failure carrying no upstream body, token or request URL."""

    def __init__(self, reason_code: ProviderReason, retryable: bool) -> None:
        super().__init__(reason_code)
        self.reason_code = reason_code
        self.retryable = retryable


class Provider(Protocol):
    def fetch(self, req: ProviderRequest) -> ProviderResult: ...
