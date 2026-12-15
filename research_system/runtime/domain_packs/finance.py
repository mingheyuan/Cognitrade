"""Expose the full installed finance provider to the agent runtime."""

from collections.abc import Callable
from typing import cast

from research_system import registrations

from .providers import FinanceProvider

# The runtime also consumes analysis and report capabilities of this entry point.
load_finance_provider = cast(
    Callable[[], FinanceProvider], registrations.load_finance_provider
)
finance = cast(FinanceProvider, registrations.finance)
