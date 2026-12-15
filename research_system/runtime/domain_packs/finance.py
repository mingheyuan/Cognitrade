"""Bind the installed finance provider at runtime startup."""

import tomllib
from collections.abc import Callable
from importlib.metadata import EntryPoint
from pathlib import Path

from .providers import FinanceProvider


def load_finance_provider() -> FinanceProvider:
    # Only the application installation supplies executable entry points.
    # Workspaces and individual requests cannot select a Python module.
    catalog = Path(__file__).resolve().parents[3] / "domain_packs" / "registrations.toml"
    with catalog.open("rb") as stream:
        target = tomllib.load(stream)["providers"]["finance"]
    entry = EntryPoint(name="finance", value=target, group="cognitrade.providers")
    factory: Callable[[], FinanceProvider] = entry.load()
    return factory()


finance = load_finance_provider()
