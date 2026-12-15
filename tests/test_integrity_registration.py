from copy import deepcopy

from domain_packs.finance_ashare.subagents import (
    uzi_392_native_methods,
    uzi_methodology,
)
from domain_packs.finance_ashare.tools.uzi_data_recovery import assess_integrity
from research_system.runtime import finance


def test_recovery_resolves_the_registered_feature_and_native_builders() -> None:
    assert finance.build_features is uzi_methodology.build_features
    assert finance.native_methods.build_uzi_raw is uzi_392_native_methods.build_uzi_raw


def test_integrity_keeps_the_input_and_first_symbol_order() -> None:
    rows = [{"symbol": "600519", "snapshot_type": "market", "facts": {"price": 100}}]
    original = deepcopy(rows)
    result = assess_integrity(rows, ["600519", "000001", "600519"])
    assert [report["symbol"] for report in result["symbols"]] == ["600519", "000001"]
    assert rows == original
