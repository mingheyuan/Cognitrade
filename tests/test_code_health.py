"""Pin the counting units and the scope of the code-health ratchet."""

from pathlib import Path

import pytest

from scripts.code_health import check, count_lines, measure


@pytest.mark.parametrize(
    "exit_line",
    [
        "pass",
        "continue",
        "return",
        "return None",
        "return {}",
        "return []",
        'return ""',
        "return False",
    ],
)
def test_silent_handler_requires_immediate_exit(exit_line: str) -> None:
    lines = ["except Exception as error:", f"    {exit_line}"]
    assert count_lines(lines)["swallowed_broad_except"] == 1
    lines.insert(1, '    logger.exception("failed")')
    assert count_lines(lines)["swallowed_broad_except"] == 0


def test_lines_and_occurrences_are_distinct() -> None:
    counts = count_lines(
        [
            "if not isinstance(item, dict):",
            "    return records or {}",
            "if isinstance(value, str):",
            "    raise ValueError(value)",
            "items = first or [] or []",
            "def f(a: dict[str, Any]) -> dict[str, Any]:",
            "    return a",
            "except Exception:",
            "    return value",
        ]
    )
    assert counts == {
        "broad_except": 1,
        "swallowed_broad_except": 0,
        "or_empty_lines": 2,
        "isinstance_guards": 2,
        "dict_str_any": 2,
    }


def test_imports_include_tests_but_other_metrics_exclude_them(tmp_path: Path) -> None:
    common = tmp_path / "research_system/common"
    vendor = tmp_path / "domain_packs/finance_ashare/vendor"
    tests = tmp_path / "tests"
    scripts = tmp_path / "scripts"
    for directory in (common, vendor, tests, scripts):
        directory.mkdir(parents=True)
    source = (
        "from domain_packs.example import (\n    public,\n    _private,\n)\n"
        "def _hash(x):\n    return x or {}\n"
    )
    for directory in (vendor, tests, scripts):
        (directory / "example.py").write_text(source, encoding="utf-8")
    (common / "numbers.py").write_text(
        "def _number(x):\n    return x\n", encoding="utf-8"
    )
    (tests / "other.py").write_text(
        "from research_system.example import _name\n", encoding="utf-8"
    )
    counts = measure(tmp_path)
    assert counts["private_cross_imports"] == 3
    assert counts["duplicate_helpers"] == 1
    assert counts["or_empty_lines"] == 1


def test_function_length_includes_first_and_last_lines(tmp_path: Path) -> None:
    folder = tmp_path / "scripts"
    folder.mkdir()
    (folder / "example.py").write_text(
        "def first():\n"
        + "    run()\n" * 198
        + "async def second():\n"
        + "    await run()\n" * 199,
        encoding="utf-8",
    )
    assert measure(tmp_path)["functions_ge_200"] == 1


def test_one_regression_fails_even_if_another_metric_improves() -> None:
    baseline = {"broad_except": 2, "swallowed_broad_except": 1}
    assert check(baseline, baseline) == 0
    assert check({"broad_except": 1, "swallowed_broad_except": 1}, baseline) == 0
    assert check({"broad_except": 3, "swallowed_broad_except": 0}, baseline) == 1


def test_cannot_silently_drop_a_metric() -> None:
    with pytest.raises(ValueError, match="Baseline metrics differ"):
        check({"broad_except": 2}, {"broad_except": 2, "duplicate_helpers": 1})
