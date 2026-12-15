"""Detect reciprocal package dependencies including local and relative imports."""

from pathlib import Path

from grimp import ImportGraph

from scripts.import_contracts import bidirectional_dependencies, dependencies


def write_module(root: Path, module: str, source: str) -> None:
    path = root.joinpath(*module.split(".")).with_suffix(".py")
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(source, encoding="utf-8")


def test_relative_and_function_local_dependencies_count_once(tmp_path: Path) -> None:
    write_module(tmp_path, "research_system.first.__init__", "from ..second import config\n")
    write_module(tmp_path, "research_system.first.worker", "import research_system.second.api as jobs\n")
    write_module(
        tmp_path,
        "research_system.second.api",
        "def run():\n    from research_system import first as engine\n",
    )
    assert list(dependencies("bidirectional", ImportGraph(), tmp_path)) == [
        "research_system.first <-> research_system.second"
    ]


def test_vendor_code_and_internal_edges_do_not_create_a_pair(tmp_path: Path) -> None:
    write_module(tmp_path, "research_system.jobs.run", "from .store import open_jobs\n")
    write_module(tmp_path, "research_system.jobs.store", "import research_system.jobs.run\n")
    write_module(tmp_path, "domain_packs.demo.tools.run", "import domain_packs.demo.vendor\n")
    write_module(tmp_path, "domain_packs.demo.vendor.api", "from ..tools import run\n")
    assert list(bidirectional_dependencies(tmp_path)) == []


def test_pack_layers_and_framework_are_distinct(tmp_path: Path) -> None:
    write_module(
        tmp_path,
        "domain_packs.demo.tools.runner",
        "from ..skills import policy\nimport research_system.services.report\n",
    )
    write_module(tmp_path, "domain_packs.demo.skills.policy", "from .. import tools\n")
    write_module(tmp_path, "research_system.services.report", "from domain_packs.demo import tools\n")
    assert list(bidirectional_dependencies(tmp_path)) == [
        "domain_packs.demo.skills <-> domain_packs.demo.tools",
        "domain_packs.demo.tools <-> research_system.services",
    ]
