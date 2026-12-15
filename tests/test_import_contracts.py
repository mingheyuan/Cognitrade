"""Exercise project-specific Import Linter rules with a small repository."""

from pathlib import Path

import pytest
from grimp import ImportGraph

from scripts.import_contracts import (
    api_dependencies,
    check_edges,
    contract_dependencies,
    pack_dependencies,
    private_dependencies,
)


@pytest.fixture
def graph() -> ImportGraph:
    result = ImportGraph()
    for package in ("api", "contracts"):
        result.add_module(f"research_system.{package}")
    return result


def connect(graph: ImportGraph, source: str, target: str) -> None:
    graph.add_import(
        importer=source,
        imported=target,
        line_number=1,
        line_contents=f"import {target}",
    )


@pytest.mark.parametrize(
    "target",
    [
        "research_system.contracts.fields",
        "research_system.common",
        "pydantic",
        "datetime",
    ],
)
def test_contracts_can_use_shared_types(graph: ImportGraph, target: str) -> None:
    connect(graph, "research_system.contracts.jobs", target)
    assert list(contract_dependencies(graph)) == []


@pytest.mark.parametrize(
    "target", ["sqlalchemy", "research_system.runtime", "domain_packs"]
)
def test_contracts_reject_implementation_dependencies(
    graph: ImportGraph, target: str
) -> None:
    connect(graph, "research_system.contracts.jobs", target)
    assert list(contract_dependencies(graph)) == [
        f"research_system.contracts.jobs -> {target}"
    ]


def test_api_only_reaches_package_exports(graph: ImportGraph) -> None:
    source = "research_system.api.routes.reports"
    for target in (
        "research_system.api.models",
        "research_system.runtime",
        "research_system.runtime.jobs",
    ):
        connect(graph, source, target)
    assert list(api_dependencies(graph)) == [
        f"{source} -> research_system.runtime.jobs"
    ]


def test_domain_dependencies_retain_the_full_namespace_and_multiplicity(
    tmp_path: Path,
) -> None:
    file = tmp_path / "research_system" / "task.py"
    file.parent.mkdir()
    file.write_text(
        "from domain_packs.x import run\n"
        "def fetch():\n"
        "    from domain_packs.x import load\n"
        "    import domain_packs.y as pack\n",
        encoding="utf-8",
    )
    assert sorted(pack_dependencies(tmp_path)) == [
        "research_system/task.py -> domain_packs.x",
        "research_system/task.py -> domain_packs.x",
        "research_system/task.py -> domain_packs.y",
    ]


def test_relative_and_aliased_private_names_include_tests_and_exclude_vendor(
    tmp_path: Path,
) -> None:
    for folder in ("tests", "domain_packs/example/vendor"):
        file = tmp_path / folder / "caller.py"
        file.parent.mkdir(parents=True)
        file.write_text(
            "from .fixtures import _rows as rows, public as _local\n"
            "from research_system.runtime import _queue\n"
            "import research_system._internal as internal\n",
            encoding="utf-8",
        )
    assert sorted(private_dependencies(tmp_path)) == [
        "tests/caller.py -> research_system._internal",
        "tests/caller.py -> research_system.runtime._queue",
        "tests/caller.py -> tests.fixtures._rows",
    ]


def test_growing_and_obsolete_allowances_both_fail() -> None:
    edge = "tests/caller.py -> tests.fixtures._rows"
    assert check_edges(iter([edge]), [edge]).kept
    assert check_edges(iter([edge, edge]), [edge]).metadata["added"] == [edge]
    assert not check_edges(iter([edge, edge]), [edge]).kept
    assert check_edges(iter([]), [edge]).metadata["stale"] == [edge]
    assert not check_edges(iter([]), [edge]).kept


@pytest.mark.parametrize(
    ("statement", "permitted"),
    [
        ("from typing_extensions import TypedDict", True),
        ("import typing_extensions", False),
        ("from typing_extensions import Protocol", False),
        ("from typing_extensions import TypedDict, Protocol", False),
    ],
)
def test_only_the_pydantic_typed_dict_backport_is_permitted(
    graph: ImportGraph, statement: str, permitted: bool
) -> None:
    graph.add_import(
        importer="research_system.contracts.jobs",
        imported="typing_extensions",
        line_number=3,
        line_contents=statement,
    )
    violations = list(contract_dependencies(graph))
    assert (not violations) is permitted


def test_pytest_sibling_imports_use_the_same_key_as_package_imports(
    tmp_path: Path,
) -> None:
    folder = tmp_path / "tests" / "market_data"
    folder.mkdir(parents=True)
    (folder / "test_source.py").write_text("_rows = []\n", encoding="utf-8")
    (folder / "test_consumer.py").write_text(
        "from test_source import _rows as rows\n"
        "from tests.market_data.test_source import _rows\n"
        "from pathlib import Path\n",
        encoding="utf-8",
    )
    assert list(private_dependencies(tmp_path)) == [
        "tests/market_data/test_consumer.py -> tests.market_data.test_source._rows",
        "tests/market_data/test_consumer.py -> tests.market_data.test_source._rows",
    ]
