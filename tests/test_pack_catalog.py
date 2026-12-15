import json
from pathlib import Path

import pytest

from research_system.runtime.domain_packs.registry import DomainPackRegistry


def write_pack(root: Path, version: str) -> Path:
    source = root / version
    for directory in DomainPackRegistry.REQUIRED_DIRECTORIES:
        (source / directory).mkdir(parents=True)
    manifest = {
        "domain_id": "demo",
        "version": version,
        "description": "Local query fixture",
        "artifact_types": [{"artifact_type": "summary"}],
        "capabilities": [
            {
                "subagent_type": "reader",
                "capability": "demo.read",
                "implementation": "subagents.read:run",
                "produces": [{"artifact_type": "summary"}],
            }
        ],
    }
    (source / "domain.yaml").write_text(json.dumps(manifest), encoding="utf-8")
    (source / "subagents" / "read.py").write_text(
        f"def run():\n    return {version!r}\n", encoding="utf-8"
    )
    (source / "artifact_schemas" / "summary.json").write_text(
        json.dumps({"type": "object", "title": version}), encoding="utf-8"
    )
    return source


@pytest.fixture
def packs(tmp_path: Path) -> DomainPackRegistry:
    registry = DomainPackRegistry.load(tmp_path / "active")
    registry.install(write_pack(tmp_path, "1.0.0"))
    registry.install(write_pack(tmp_path, "2.0.0"), replace=True)
    return registry


def test_versioned_callables_remain_separate_across_reload(
    packs: DomainPackRegistry,
) -> None:
    older = packs.resolve_executor(
        domain_id="demo", capability="demo.read", version="1.0.0"
    )
    active = packs.resolve_executor(domain_id="demo", capability="demo.read")
    assert older() == "1.0.0"
    assert active() == "2.0.0"
    assert (
        packs.resolve_callable(
            domain_id="demo", implementation="subagents.read:run", version="2.0.0"
        )
        is active
    )
    fresh = packs.reload().resolve_executor(domain_id="demo", capability="demo.read")
    assert fresh is not active
    assert fresh() == active()


def test_file_schema_cache_returns_fresh_top_level_mappings(
    packs: DomainPackRegistry,
) -> None:
    for version in ("2.0.0", "1.0.0"):
        schema = packs.artifact_schema(
            domain_id="demo", artifact_type="summary", version=version
        )
        assert schema["title"] == version
        schema["title"] = "local"
        assert (
            packs.artifact_schema(
                domain_id="demo", artifact_type="summary", version=version
            )["title"]
            == version
        )


def test_memory_catalog_filters_retain_manifest_order_and_do_not_require_a_path(
    packs: DomainPackRegistry,
) -> None:
    memory = DomainPackRegistry(packs.list())
    selected = memory.capabilities(
        domain_id="demo", capability="demo.read", produces="summary"
    )
    assert [entry.subagent_type for entry in selected] == ["reader"]
    assert (
        memory.capabilities(
            domain_id="demo", capability="demo.read", produces="no-match"
        )
        == []
    )
    assert memory.tool_definitions(domain_id="demo") == []
    with pytest.raises(KeyError, match="no installed path"):
        memory.pack_path("demo")
    with pytest.raises(KeyError, match="unknown domain pack version"):
        memory.get("demo", version="1.0.0")
