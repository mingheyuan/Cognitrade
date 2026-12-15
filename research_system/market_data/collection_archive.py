"""Configuration and provider boundaries of the research archive."""

from __future__ import annotations

import os
from dataclasses import dataclass
from typing import TYPE_CHECKING, cast

from pydantic import JsonValue

from research_system.configuration.settings import Settings

if TYPE_CHECKING:
    from research_system.market_data.collection import MarketDataCollectionCoordinator


def archive_failure_code(exc: Exception) -> JsonValue:
    # An injected archive or postfetch provider can expose its own optional code.
    return cast(JsonValue, getattr(exc, "code", type(exc).__name__))


def parse_archive_seconds(settings: object | None, key: str, default: int) -> float:
    """Read one archive limit, respecting explicit overrides on external settings."""
    try:
        value = os.environ.get(f"UZI_{key.upper()}", str(default))
        # Settings forbids extra fields. Only external configurations can override these limits.
        if settings is not None and type(settings) is not Settings:
            value = getattr(settings, key, value)
        seconds = float(value)
    except (TypeError, ValueError):
        # A malformed override uses the original per-limit default, even if the env value is valid.
        seconds = float(default)
    return seconds


@dataclass
class CollectionArchive:
    coordinator: MarketDataCollectionCoordinator

    def budget_seconds(self, symbol_count: int) -> float:
        settings = self.coordinator.settings
        per_symbol = parse_archive_seconds(settings, "research_archive_per_symbol_seconds", 360)
        max_seconds = parse_archive_seconds(settings, "research_archive_max_seconds", 3600)
        count = max(1, int(symbol_count or 1))
        bounded_max = max(600.0, max_seconds)
        return min(max(600.0, count * max(60.0, per_symbol)), bounded_max)
