from __future__ import annotations

import logging
import re
from unittest.mock import patch

import pytest

from domain_packs.finance_ashare.subagents import uzi_392_native_methods as methods


@pytest.mark.parametrize(
    ("method", "operation"),
    [("dcf", "uzi.native_stock"), ("holding_rebalance", "uzi.native_portfolio")],
)
def test_native_initialization_failure_preserves_scoped_counter_and_redaction(
    method: str, operation: str, caplog: pytest.LogCaptureFixture
) -> None:
    args = {"portfolio_holdings": [{"symbol": "A"}]}
    with (
        patch.object(methods, "build_uzi_raw", return_value={"dimensions": {}}),
        patch.object(
            methods,
            "_initialize_native_imports",
            side_effect=ImportError("private evidence"),
        ),
        caplog.at_level(logging.ERROR, logger="research_system.runtime.event_store"),
    ):
        for _ in range(2):
            out = methods.execute_native_method(method, [], ["600000"], args)
            assert out["quality_status"] == "data_gap"
            assert out["results"][0]["result"] is None
            assert out["results"][0]["data_gap"][-1] == "native_exception:ImportError"
    escaped = re.escape(operation)
    counts = [
        int(n)
        for n in re.findall(
            rf"{escaped} failed type=ImportError count=(\d+)", caplog.text
        )
    ]
    assert len(counts) == 2
    assert counts[1] == counts[0] + 1
    assert "private evidence" not in caplog.text


def test_missing_holdings_never_initialize_native_libraries() -> None:
    with patch.object(methods, "_initialize_native_imports") as initialize:
        out = methods.execute_native_method(
            "portfolio_rebalance", [], [], {"portfolio_holdings": []}
        )
    initialize.assert_not_called()
    assert out["data_gap"] == ["portfolio_holdings_missing"]
