import json
import subprocess
from collections.abc import Mapping, Sequence
from pathlib import Path
from unittest.mock import patch

import pytest

from research_system.strategies.backtesting.instruments import InstrumentResolver
from research_system.strategies.backtesting.signal_core import HikyuuSignalCore
from research_system.strategies.errors import StrategyDomainError

CORE = "research_system.strategies.backtesting.signal_core"


def _events(root: Path) -> Sequence[Mapping[str, object]]:
    core = HikyuuSignalCore(root, timeout_seconds=1)
    with patch(CORE + ".find_spec", return_value=object()):
        return core.events(
            instrument=InstrumentResolver.resolve_stock("600001", "合成行情"),
            bars=[
                {"date": "2026-02-03", "open": 10, "high": 12, "low": 9, "close": 11}
            ],
            signals=[
                {
                    "id": "s",
                    "effective_from": "2026-02-03",
                    "state": "ALLOW_BUY",
                    "revision": 1,
                }
            ],
            fast_period=2,
            slow_period=3,
        )


def test_signal_request_uses_a_private_home_and_cleans_its_files(
    tmp_path: Path,
) -> None:
    event = {
        "date": "2026-02-03",
        "signal_id": "s",
        "side": "buy",
        "source_report_set_id": "r",
    }

    def invoke(
        cmd: list[str], *, env: dict[str, str], timeout: int, **kwargs: object
    ) -> subprocess.CompletedProcess[str]:
        req, out = map(Path, cmd[-2:])
        assert req.parent == out.parent
        assert req.parent.parent == tmp_path / "requests"
        assert req.name == "request.json" and out.name == "response.json"
        assert cmd[1:3] == [
            "-m",
            "research_system.strategies.backtesting.hikyuu_signal_runner",
        ]
        assert env["HOME"] == str(tmp_path / "home")
        assert env["MPLCONFIGDIR"] == str(tmp_path / "home" / ".cache" / "matplotlib")
        assert (env["GIT_PYTHON_REFRESH"], env["QT_QPA_PLATFORM"]) == (
            "quiet",
            "offscreen",
        )
        assert timeout == 10
        assert kwargs == {"check": False, "capture_output": True, "text": True}
        request = json.loads(req.read_text(encoding="utf-8"))
        assert request["operation"] == "report_gate_signals"
        assert (request["symbol"], request["name"], request["asset_type"]) == (
            "600001",
            "合成行情",
            "stock",
        )
        assert request["signals"][0]["id"] == "s"
        assert request["bars"][0]["close"] == 11
        assert (request["fast_period"], request["slow_period"]) == (2, 3)
        out.write_text(json.dumps({"events": [None, event]}), encoding="utf-8")
        return subprocess.CompletedProcess(cmd, 0, "", "")

    with patch(CORE + ".subprocess.run", side_effect=invoke):
        assert _events(tmp_path) == [event]
    assert not list((tmp_path / "requests").iterdir())


def test_timeout_keeps_its_cause_and_cleans_up(tmp_path: Path) -> None:
    cause = subprocess.TimeoutExpired("engine", 10)
    with (
        patch(CORE + ".subprocess.run", side_effect=cause),
        pytest.raises(StrategyDomainError) as error,
    ):
        _events(tmp_path)
    assert (error.value.code, error.value.status_code) == (
        "backtest_engine_timeout",
        504,
    )
    assert error.value.__cause__ is cause
    assert not list((tmp_path / "requests").iterdir())


@pytest.mark.parametrize("returncode", [0, 2])
def test_no_response_retains_last_2000_characters_of_diagnostics(
    tmp_path: Path, returncode: int
) -> None:
    completed = subprocess.CompletedProcess(
        ["engine"], returncode, " end \n", " x" + "e" * 2200
    )
    with (
        patch(CORE + ".subprocess.run", return_value=completed),
        pytest.raises(StrategyDomainError) as error,
    ):
        _events(tmp_path)
    assert (error.value.code, error.value.status_code) == (
        "backtest_engine_failed",
        500,
    )
    assert error.value.details == {"diagnostics": "e" * 1996 + "\nend"}
    assert not list((tmp_path / "requests").iterdir())


def test_broken_response_json_keeps_decoder_cause(tmp_path: Path) -> None:
    def invalid(cmd: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
        Path(cmd[-1]).write_text("{", encoding="utf-8")
        return subprocess.CompletedProcess(cmd, 0, "", "")

    with (
        patch(CORE + ".subprocess.run", side_effect=invalid),
        pytest.raises(StrategyDomainError) as error,
    ):
        _events(tmp_path)
    assert (error.value.code, error.value.status_code) == (
        "backtest_engine_invalid_output",
        500,
    )
    assert isinstance(error.value.__cause__, json.JSONDecodeError)
    assert not list((tmp_path / "requests").iterdir())


def test_missing_dependency_does_not_start_a_child(tmp_path: Path) -> None:
    with (
        patch(CORE + ".find_spec", return_value=None),
        patch(CORE + ".subprocess.run") as run,
        pytest.raises(StrategyDomainError) as error,
    ):
        HikyuuSignalCore(tmp_path).events(
            instrument=InstrumentResolver.resolve_stock("600001"),
            bars=[],
            signals=[],
            fast_period=2,
            slow_period=3,
        )
    run.assert_not_called()
    assert (error.value.code, error.value.status_code) == (
        "backtest_engine_unavailable",
        503,
    )
    assert not (tmp_path / "requests").exists()
