import subprocess
import sys

import pytest

from research_system import registrations
from research_system.adapters import finance as adapter
from research_system.runtime.domain_packs import finance as runtime


def test_runtime_and_adapters_hold_the_same_installed_provider() -> None:
    assert runtime.finance is adapter.finance is registrations.finance
    assert runtime.load_finance_provider is registrations.load_finance_provider
    assert adapter.finance.dimensions is runtime.finance.dimensions
    assert adapter.finance.native_sources is runtime.finance.native_sources


@pytest.mark.parametrize(
    "first",
    [
        "research_system.adapters.finance",
        "research_system.runtime.domain_packs.finance",
    ],
)
def test_loading_order_does_not_create_another_provider(first: str) -> None:
    program = """
import sys
from importlib import import_module

initial = import_module(sys.argv[1]).finance
from research_system.adapters.finance import finance
from research_system.runtime.domain_packs.finance import finance as runtime

assert initial is finance is runtime
assert finance.native_sources.SOURCE_DEADLINE is runtime.native_sources.SOURCE_DEADLINE
"""
    subprocess.run([sys.executable, "-c", program, first], check=True)
