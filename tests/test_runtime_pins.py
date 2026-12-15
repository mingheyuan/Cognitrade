"""Behavior changes invalidate report pins, implementation names do not."""

import json
import shutil
import subprocess
import sys
from collections.abc import Iterator
from pathlib import Path
from types import SimpleNamespace

import pytest

from domain_packs.finance_ashare import prompt_contract, prompt_templates
from research_system.market_data import runtime_pins

ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture(autouse=True)
def clear_deployment_cache() -> Iterator[None]:
    runtime_pins.deployed_prompt_hash.cache_clear()
    yield
    runtime_pins.deployed_prompt_hash.cache_clear()


def fresh_hash() -> str:
    runtime_pins.deployed_prompt_hash.cache_clear()
    return runtime_pins.deployed_prompt_hash()


def test_private_renames_in_a_fresh_deployment_leave_hash_unchanged(
    tmp_path: Path,
) -> None:
    for package in ("research_system", "domain_packs"):
        shutil.copytree(
            ROOT / package,
            tmp_path / package,
            ignore=shutil.ignore_patterns("__pycache__"),
        )
    for filename, name in (
        (
            "domain_packs/finance_ashare/subagents/runtime.py",
            "_snapshot_quality_reasons",
        ),
        ("research_system/runtime/agent_os.py", "_AgentOSGraphRunnerAdapter"),
    ):
        source = tmp_path / filename
        before = source.read_text(encoding="utf-8")
        assert name in before
        source.write_text(before.replace(name, name + "_renamed"), encoding="utf-8")
    result = subprocess.check_output(
        [
            sys.executable,
            "-B",
            "-c",
            (
                "from research_system.strategies import runtime_pins as pins; "
                "from pathlib import Path; "
                "assert Path(pins.__file__).is_relative_to(Path.cwd()); "
                "print(pins.deployed_prompt_hash())"
            ),
        ],
        cwd=tmp_path,
        text=True,
    )
    assert result.strip() == fresh_hash()


@pytest.mark.parametrize(
    "key", ["analysis", "roleplay_user", "source_attribution", "research_user"]
)
def test_prompt_text_changes_hash(key: str, monkeypatch: pytest.MonkeyPatch) -> None:
    previous = fresh_hash()
    templates = prompt_templates.TEMPLATES
    monkeypatch.setitem(templates, key, templates[key] + "\nOffline test instruction.")
    assert fresh_hash() != previous


def test_schema_content_changes_hash_but_whitespace_does_not(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    previous = fresh_hash()
    schemas = tmp_path / "artifact_schemas"
    shutil.copytree(prompt_contract.PACK_ROOT / "artifact_schemas", schemas)
    monkeypatch.setattr(prompt_contract, "PACK_ROOT", tmp_path)
    path = schemas / "uzi_native_analysis.json"
    schema = json.loads(path.read_text(encoding="utf-8"))
    path.write_text(json.dumps(schema, indent=4), encoding="utf-8")
    assert fresh_hash() == previous
    schema["properties"]["test_field"] = {"type": "string"}
    path.write_text(json.dumps(schema), encoding="utf-8")
    assert fresh_hash() != previous


@pytest.mark.parametrize(
    "key",
    [
        "BEHAVIOR_VERSION",
        "PROJECTION_VERSION",
        "REPLAY_POLICY",
        "UZI_SOURCE_COMMIT",
        "UZI_REPORT_VERSION",
    ],
)
def test_explicit_versions_change_hash(
    key: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    previous = fresh_hash()
    value = (
        runtime_pins.BEHAVIOR_VERSION + 1
        if key == "BEHAVIOR_VERSION"
        else "next-version"
    )
    monkeypatch.setattr(runtime_pins, key, value)
    assert fresh_hash() != previous


@pytest.mark.parametrize(
    ("key", "value"),
    [
        ("default_model", "other-model"),
        ("codex_reasoning_effort", "medium"),
        ("codex_model_provider", "fixture"),
        ("uzi_medium_analysis_reasoning_effort", "xhigh"),
    ],
)
def test_publication_uses_effective_model_settings(key: str, value: str) -> None:
    previous = fresh_hash()
    assert runtime_pins.deployed_workflow_pins()["prompt_hash"] == previous
    configured = SimpleNamespace(**{key: value})
    assert runtime_pins.deployed_workflow_pins(configured)["prompt_hash"] != previous


def test_adapter_source_checksum_is_metadata_only(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    previous = fresh_hash()
    identity = runtime_pins.execution_identity()
    identity["adapter_source_hash"] = "b" * 64
    monkeypatch.setattr(runtime_pins, "execution_identity", lambda: identity)
    assert fresh_hash() == previous
    identity["transport_version"] = "another-transport"
    assert fresh_hash() != previous
