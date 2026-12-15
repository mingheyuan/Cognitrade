from pathlib import Path
from unittest.mock import patch

import pytest

from research_system.api.veighna_paper_adapter import VeighNaPaperAdapter
from research_system.runtime import VeighNaRuntime


def test_deployment_and_paper_engine_share_status_when_not_installed(
    tmp_path: Path,
) -> None:
    with patch("research_system.runtime.veighna.find_spec", return_value=None):
        runtime = VeighNaRuntime(tmp_path)
        adapter = VeighNaPaperAdapter(runtime_root=tmp_path)
    assert runtime.runtime_root == adapter.runtime_root == tmp_path.resolve()
    assert runtime.status() == adapter.status()
    assert adapter.status()["available"] is False
    assert adapter.status()["capabilities"]["tick_crossing"] is False


def test_native_import_failure_restores_home_and_reports_unavailable(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    import os

    original = str(tmp_path / "home")
    monkeypatch.setenv("HOME", original)
    with (
        patch("research_system.runtime.veighna.find_spec", return_value=object()),
        patch(
            "research_system.runtime.veighna.import_module",
            side_effect=ImportError("private"),
        ),
    ):
        runtime = VeighNaRuntime(tmp_path / "engine")
    assert os.environ["HOME"] == original
    assert runtime.status()["available"] is False
    assert runtime.status()["load_error"]
    assert "paper.load_engine failed type=ImportError" in caplog.text
    assert "private" not in caplog.text
