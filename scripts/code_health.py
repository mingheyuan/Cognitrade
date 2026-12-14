"""Measure the refactoring baseline or check it without updating its limits."""

from __future__ import annotations

import argparse
import ast
import json
import re
from collections import Counter
from pathlib import Path
from typing import cast

ROOT = Path(__file__).resolve().parents[1]
SOURCE_DIRS = ("research_system", "domain_packs", "scripts")
HELPERS = {
    "_number",
    "_date",
    "_code",
    "_now",
    "_hash",
    "_iso",
    "_utc",
    "_aware_utc",
    "_to_float",
    "_parse_date",
}
BROAD = re.compile(r"\bexcept\s+Exception\b")
SWALLOWED = re.compile(
    r"""(?:pass|continue|return(?: (?:None|\{\}|\[\]|""|''|False))?)\s*(?:#.*)?$"""
)
EMPTY = re.compile(r"\bor (?:\{\}|\[\])")
GUARD = re.compile(r"if (?:not )?isinstance\(.+\):\s*(?:#.*)?$")
EXIT = re.compile(r"(?:return|continue|raise)\b")
DICT = re.compile(r"dict\[str, Any\]")


def count_lines(lines: list[str]) -> Counter[str]:
    # Line metrics deliberately examine the next physical line, including blank lines.
    counts: Counter[str] = Counter()
    previous = ""
    for line in lines:
        counts["broad_except"] += bool(BROAD.search(line))
        counts["swallowed_broad_except"] += bool(
            BROAD.search(previous) and SWALLOWED.fullmatch(line.strip())
        )
        counts["or_empty_lines"] += bool(EMPTY.search(line))
        counts["dict_str_any"] += len(DICT.findall(line))
        counts["isinstance_guards"] += bool(
            GUARD.fullmatch(previous.lstrip()) and EXIT.match(line.lstrip())
        )
        previous = line
    return counts


def imports_private_name(node: ast.ImportFrom) -> bool:
    # A parenthesized import is still one statement, regardless of line breaks.
    return (
        node.level == 0
        and node.module is not None
        and node.module.partition(".")[0] in {"research_system", "domain_packs"}
        and any(name.name.startswith("_") for name in node.names)
    )


def measure(root: Path) -> dict[str, int]:
    counts: Counter[str] = Counter(
        swallowed_broad_except=0,
        broad_except=0,
        or_empty_lines=0,
        isinstance_guards=0,
        dict_str_any=0,
        duplicate_helpers=0,
        functions_ge_200=0,
        private_cross_imports=0,
    )
    for folder in (*SOURCE_DIRS, "tests"):
        for path in (root / folder).rglob("*.py"):
            relative = path.relative_to(root)
            if "vendor" in relative.parts:
                continue
            source = path.read_text(encoding="utf-8")
            if folder != "tests":
                counts.update(count_lines(source.splitlines()))
            for node in ast.walk(ast.parse(source, filename=str(relative))):
                if isinstance(node, ast.ImportFrom):
                    counts["private_cross_imports"] += imports_private_name(node)
                elif folder != "tests" and isinstance(
                    node, (ast.FunctionDef, ast.AsyncFunctionDef)
                ):
                    counts["duplicate_helpers"] += (
                        node.name in HELPERS and "common" not in relative.parts
                    )
                    counts["functions_ge_200"] += (
                        cast(int, node.end_lineno) - node.lineno + 1 >= 200
                    )
    return dict(counts)


def check(counts: dict[str, int], baseline: dict[str, int]) -> int:
    if counts.keys() != baseline.keys():
        raise ValueError(f"Baseline metrics differ: {counts.keys() ^ baseline.keys()}")
    failed = False
    for key, current in counts.items():
        limit = baseline[key]
        failed |= current > limit
        print(f"{key}: {limit} -> {current}" + (" FAIL" if current > limit else ""))
    return int(failed)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--check",
        action="store_true",
        help="Fail on any increase over the committed baseline.",
    )
    args = parser.parse_args()
    counts = measure(ROOT)
    if args.check:
        baseline = json.loads(
            (ROOT / "code_health_baseline.json").read_text(encoding="utf-8")
        )
        return check(counts, baseline)
    print(json.dumps(counts, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
