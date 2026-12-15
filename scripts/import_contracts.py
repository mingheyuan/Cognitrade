"""Import Linter checks for module boundaries and imported Python names."""

from __future__ import annotations

import ast
import sys
from collections import Counter
from collections.abc import Iterator
from importlib.util import resolve_name
from pathlib import Path

from grimp import DetailedImport, ImportGraph
from importlinter.domain.contract import Contract, ContractCheck

ROOT = Path(__file__).resolve().parents[1]
PROJECTS = ("research_system", "domain_packs", "scripts", "tests")


def direct_edges(graph: ImportGraph, package: str) -> Iterator[DetailedImport]:
    for source in {package} | graph.find_descendants(package):
        for target in graph.find_modules_directly_imported_by(source):
            yield from graph.get_import_details(importer=source, imported=target)


def contract_dependencies(graph: ImportGraph) -> Iterator[str]:
    for edge in direct_edges(graph, "research_system.contracts"):
        source, target = edge["importer"], edge["imported"]
        top = target.partition(".")[0]
        if top in sys.stdlib_module_names or top == "pydantic":
            continue
        # Pydantic rejects typing.TypedDict on the Python 3.11 CI runtime.
        if (
            target == "typing_extensions"
            and edge["line_contents"].strip()
            == "from typing_extensions import TypedDict"
        ):
            continue
        package = ".".join(target.split(".")[:2])
        if package not in {"research_system.contracts", "research_system.common"}:
            yield f"{source} -> {target}"


def api_dependencies(graph: ImportGraph) -> Iterator[str]:
    for edge in direct_edges(graph, "research_system.api"):
        source, target = edge["importer"], edge["imported"]
        parts = target.split(".")
        if len(parts) > 2 and parts[0] == "research_system" and parts[1] != "api":
            yield f"{source} -> {target}"


def imports(path: Path, root: Path) -> Iterator[tuple[str, tuple[str, ...]]]:
    package = ".".join(path.relative_to(root).parts[:-1])
    tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom):
            target = resolve_name("." * node.level + (node.module or ""), package)
            yield target, tuple(alias.name for alias in node.names)
        elif isinstance(node, ast.Import):
            for alias in node.names:
                yield alias.name, ()


def pack_dependencies(root: Path) -> Iterator[str]:
    # Grimp collapses external namespace packages to one node. Preserve the
    # actual module so an existing dependency cannot authorize another pack.
    for path in (root / "research_system").rglob("*.py"):
        for target, _ in imports(path, root):
            if target.partition(".")[0] == "domain_packs":
                yield f"{path.relative_to(root).as_posix()} -> {target}"


def project_target(path: Path, root: Path, target: str) -> str | None:
    top = target.partition(".")[0]
    if top in PROJECTS:
        return target
    # Pytest also places a test module's directory on the import path.
    relative = path.relative_to(root)
    if relative.parts[0] == "tests" and (path.parent / f"{top}.py").is_file():
        return ".".join((*relative.parts[:-1], target))
    return None


def private_dependencies(root: Path) -> Iterator[str]:
    for folder in PROJECTS:
        for path in (root / folder).rglob("*.py"):
            relative = path.relative_to(root)
            if "vendor" in relative.parts:
                continue
            for module, members in imports(path, root):
                target = project_target(path, root, module)
                if target is None:
                    continue
                if any(part.startswith("_") for part in target.split(".")):
                    yield f"{relative.as_posix()} -> {target}"
                for member in members:
                    if member.startswith("_"):
                        yield f"{relative.as_posix()} -> {target}.{member}"


def package_group(module: str) -> str:
    # Framework layers are siblings. A pack has an additional namespace level.
    parts = module.split(".")
    depth = 3 if parts[0] == "domain_packs" else 2
    return ".".join(parts[:depth])


def package_edges(root: Path) -> Iterator[tuple[str, str]]:
    for folder in ("research_system", "domain_packs"):
        for path in (root / folder).rglob("*.py"):
            relative = path.relative_to(root)
            if "vendor" in relative.parts:
                continue
            module = ".".join(relative.with_suffix("").parts).removesuffix(".__init__")
            source = package_group(module)
            for target, members in imports(path, root):
                if target.partition(".")[0] not in {"research_system", "domain_packs"}:
                    continue
                if members and (
                    target == "research_system"
                    or target.startswith("domain_packs.") and target.count(".") == 1
                ):
                    for member in members:
                        yield source, package_group(f"{target}.{member}")
                else:
                    yield source, package_group(target)


def bidirectional_dependencies(root: Path) -> Iterator[str]:
    edges = set(package_edges(root))
    for source, target in sorted(edges):
        if source < target and (target, source) in edges:
            yield f"{source} <-> {target}"


def dependencies(rule: str, graph: ImportGraph, root: Path) -> Iterator[str]:
    match rule:
        case "contracts":
            return contract_dependencies(graph)
        case "api":
            return api_dependencies(graph)
        case "packs":
            return pack_dependencies(root)
        case "bidirectional":
            return bidirectional_dependencies(root)
        case "private":
            return private_dependencies(root)
        case _:
            raise ValueError(f"Unknown import rule {rule}")


def check_edges(actual: Iterator[str], allowed: list[str]) -> ContractCheck:
    # Repeated imports count separately, even if they occur in one source file.
    current = Counter(actual)
    baseline = Counter(allowed)
    added = sorted((current - baseline).elements())
    stale = sorted((baseline - current).elements())
    return ContractCheck(
        kept=not added and not stale,
        ignored_import_count=(current & baseline).total(),
        metadata={"added": added, "stale": stale},
    )


class ProjectImports(Contract):
    def check(self, graph: ImportGraph, verbose: bool) -> ContractCheck:
        rule = self.contract_options["id"]
        prefix = f"{rule} "
        lines = (
            (ROOT / "import_linter_baseline.txt")
            .read_text(encoding="utf-8")
            .splitlines()
        )
        allowed = [
            line.removeprefix(prefix) for line in lines if line.startswith(prefix)
        ]
        return check_edges(dependencies(rule, graph, ROOT), allowed)

    def render_broken_contract(self, check: ContractCheck) -> None:
        for entry in check.metadata["added"]:
            print(f"Disallowed import: {entry}")
        for entry in check.metadata["stale"]:
            print(f"Remove obsolete allowance: {entry}")
