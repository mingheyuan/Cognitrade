"""Bind the installed finance provider once for runtime and source adapters."""

import tomllib
from collections.abc import Callable
from importlib.metadata import EntryPoint
from pathlib import Path
from typing import Any

from research_system.contracts.finance_sources import FinanceSources


def load_finance_provider() -> FinanceSources[Any]:
    # Only the application installation supplies executable entry points.
    # Workspaces and individual requests cannot select a Python module.
    catalog = (
        Path(__file__).resolve().parents[1] / "domain_packs" / "registrations.toml"
    )
    with catalog.open("rb") as stream:
        target = tomllib.load(stream)["providers"]["finance"]
    entry = EntryPoint(name="finance", value=target, group="cognitrade.providers")
    factory: Callable[[], FinanceSources[Any]] = entry.load()
    return factory()


finance = load_finance_provider()
