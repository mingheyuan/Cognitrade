"""Source adapters consume only the installed finance source capabilities."""

from __future__ import annotations

from typing import TYPE_CHECKING

from research_system import registrations
from research_system.contracts.finance_sources import FinanceSources

if TYPE_CHECKING:
    from research_system.adapters.vendors.provider_registry import (
        VendorProviderRegistry,
    )

finance: FinanceSources[VendorProviderRegistry] = registrations.finance
