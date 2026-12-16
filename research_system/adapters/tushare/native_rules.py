"""Pinned UZI computations with all collection leaves supplied by the caller."""

from __future__ import annotations

import ast
from collections.abc import Callable, Iterable, Mapping, Sequence
from copy import deepcopy
from datetime import date, datetime, time
from functools import cache, lru_cache
from pathlib import Path
from types import CodeType, SimpleNamespace
from typing import TypeVar, cast
from urllib.parse import urlsplit

from research_system.adapters.tushare.mapping import tushare_code
from research_system.common.numbers import to_positive_float
from research_system.common.records import iter_records, parse_optional_record
from research_system.contracts.native_fields import (
    EVIDENCE_INSUFFICIENT,
    native_empty_value,
    native_field_quality,
)

NATIVE = Path(__file__).resolve().parents[3] / "domain_packs/finance_ashare/vendor/uzi_3_9_2/scripts"
MACRO_GROWTH_VERSION = "macro-growth-keywords-v1"
MACRO_GROWTH_QUERY = "{year} 中国 {industry} 增长动能 PMI 社融 M2 需求 景气度"
MACRO_GROWTH_TERMS = (
    "增长动能",
    "成长动能",
    "PMI",
    "采购经理指数",
    "社融",
    "社会融资",
    "M2",
    "需求",
    "景气度",
)
MACRO_FIELDS = ("rate_cycle", "fx_trend", "geo_risk", "commodity", "growth_momentum")


_Result = TypeVar("_Result")
_Record = Mapping[str, object]
_Topics = Mapping[str, Sequence[_Record]]
_Raw = dict[str, object]
_NativeMain = Callable[[str], dict[str, _Raw]]


def _has_material(rows: object, field: str) -> bool:
    restrict_domains = field in {"rate_cycle", "fx_trend", "growth_momentum"}
    return isinstance(rows, (list, tuple)) and any(
        isinstance(row, dict)
        and "error" not in row
        and not row.get("_budget_exceeded")
        and str(row.get("body") or "")[:200].strip()
        and (not restrict_domains or trusted_snippet(row, "3_macro"))
        for row in rows
    )


def macro_evidence_status(result: _Result, *, check_material: bool = True) -> _Result:
    """Replace empty-material defaults, while retaining evidenced native labels.

    This host policy intentionally overrides native _sentiment([]) == 中性.
    Missing labels remain empty for source merging, coverage and telemetry.
    Unrelated envelopes and explicit provider failures are left unchanged.
    """
    envelope = parse_optional_record(result)
    if envelope is None or envelope.get("error") or envelope.get("_timeout"):
        return result
    material = parse_optional_record(envelope.get("data"))
    if material is None or not (
        isinstance(material.get("web_search_snippets"), dict)
        or "observations" in material
        or any(field in material for field in MACRO_FIELDS)
    ):
        return result
    value = deepcopy(envelope)
    data = cast(_Raw, value["data"])
    snippets = data.get("web_search_snippets")
    original_sources = cast(_Raw | None, value.get("field_sources"))
    sources = dict(original_sources) if original_sources else {}
    groups = {field: field for field in MACRO_FIELDS}
    if "industry_macro_impact" in data:
        groups["industry_macro_impact"] = "industry_macro"
    for field, group in groups.items():
        # Evidence without a search envelope is an independent provider conclusion.
        missing = (
            check_material and isinstance(snippets, dict) and not _has_material(snippets.get(group), field)
        )
        missing = missing or native_empty_value(data.get(field))
        if missing:
            data[field] = EVIDENCE_INSUFFICIENT
            sources[field] = {
                "provider": "macro_evidence_policy",
                "origin": "derived",
                "evidence_status": "insufficient",
                "hypothesis": False,
                "method": "no usable material for this macro field",
                "source_fields": [f"web_search_snippets.{group}"],
            }
    if sources:
        value["field_sources"] = sources
    pipeline = cast(_Raw | None, value.get("_pipeline"))
    if not pipeline or pipeline.get("quality") != "error":
        quality = native_field_quality("3_macro", {"raw": data})
        cast(_Raw, value.setdefault("_pipeline", {})).update(quality=quality["quality"], data_gaps=quality["data_gaps"])
    return cast(_Result, value)


@cache
def compile_native_functions(
    filename: str, functions: tuple[str, ...], constants: tuple[str, ...] = ()
) -> CodeType:
    path = NATIVE / filename
    tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    selected: list[ast.stmt] = []
    for node in tree.body:
        if (
            isinstance(node, ast.FunctionDef)
            and node.name in functions
            or isinstance(node, ast.AnnAssign)
            and isinstance(node.target, ast.Name)
            and node.target.id in constants
            or isinstance(node, ast.Assign)
            and any(isinstance(t, ast.Name) and t.id in constants for t in node.targets)
        ):
            selected.append(node)
    if {n.name for n in selected if isinstance(n, ast.FunctionDef)} != set(functions):
        raise ValueError("pinned_native_functions_changed")
    return compile(ast.Module(body=selected, type_ignores=[]), str(path), "exec")


@lru_cache(maxsize=1)
def _event_code() -> CodeType:
    path = NATIVE / "fetch_events.py"
    tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    main = next(n for n in tree.body if isinstance(n, ast.FunctionDef) and n.name == "main")
    start = next(
        i
        for i, n in enumerate(main.body)
        if isinstance(n, ast.Assign)
        and any(isinstance(t, ast.Name) and t.id == "catalysts" for t in n.targets)
    )
    body = []
    for node in main.body[start:]:
        if isinstance(node, ast.Return):
            break
        body.append(node)
    return compile(ast.Module(body=body, type_ignores=[]), str(path), "exec")


def native_event_signals(disclosures: Sequence[_Record]) -> dict[str, list[object]]:
    """Return the exact native title-keyword results, including its 20/5 caps."""
    if not disclosures:
        return {}
    namespace: dict[str, object] = {"disclosures": disclosures}
    exec(_event_code(), namespace)
    return {
        "catalyst": cast(list[object], namespace["catalysts"])[:5],
        "warnings": cast(list[object], namespace["warning_items"]),
    }


@lru_cache(maxsize=1)
def _trusted_domains() -> dict[str, tuple[str, ...]]:
    namespace: dict[str, object] = {}
    exec(compile_native_functions("lib/web_search.py", (), ("TRUSTED_DOMAINS_BY_DIM",)), namespace)
    return cast(dict[str, tuple[str, ...]], namespace["TRUSTED_DOMAINS_BY_DIM"])


def trusted_snippet(row: _Record, dimension: str) -> bool:
    try:
        host = urlsplit(str(row.get("url") or "")).hostname
    except ValueError:
        # A malformed URL cannot establish a trusted publication domain.
        host = None
    if not host:
        return False
    host = host.lower()
    return any(
        host == domain or host.endswith("." + domain) for domain in _trusted_domains().get(dimension, ())
    )


def native_policy_signals(snippets: _Topics, industry: str, target: date) -> _Raw:
    usable = {
        key: [r for r in rows if str(r.get("body") or "").strip() and trusted_snippet(r, "13_policy")]
        for key, rows in snippets.items()
    }
    if not any(usable.values()):
        return {}

    def search(query: str, **_: object) -> list[_Record]:
        key = next(
            (
                key
                for phrase, key in (
                    ("政府补贴 税收优惠", "subsidy"),
                    ("监管 合规 风险", "monitoring"),
                    ("反垄断 调查", "anti_trust"),
                )
                if phrase in query
            ),
            "policy_dir",
        )
        return usable.get(key, [])[:4]

    namespace: dict[str, object] = {
        "datetime": SimpleNamespace(now=lambda: datetime.combine(target, time.min)),
        "search_trusted": search,
        "_fetch_cfachina_titles": lambda **_: [],
    }
    exec(compile_native_functions("fetch_policy.py", ("main",)), namespace)
    raw = cast(_NativeMain, namespace["main"])(industry)["data"]
    # An unavailable category must stay absent; native's placeholders are not
    # observations and must not suppress lower-priority provider evidence.
    return {
        key: raw[key]
        for key in ("policy_dir", "subsidy", "monitoring", "anti_trust")
        if usable.get(key) and raw.get(key) not in (None, "", "—")
    }


@lru_cache(maxsize=1)
def _macro_sentiment_rule() -> Callable[[list[str]], str]:
    """Reuse the pinned nested rule for the host's additional macro field."""
    path = NATIVE / "fetch_macro.py"
    tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    main = next(node for node in tree.body if isinstance(node, ast.FunctionDef) and node.name == "main")
    rule = next(
        node for node in main.body if isinstance(node, ast.FunctionDef) and node.name == "_sentiment"
    )
    namespace: dict[str, object] = {}
    exec(compile(ast.Module(body=[rule], type_ignores=[]), str(path), "exec"), namespace)
    return cast(Callable[[list[str]], str], namespace["_sentiment"])


def macro_growth_snippets(rows: Iterable[object]) -> list[_Raw]:
    """Use the native three-result/200-character summary limits; no empty defaults."""
    output = []
    for row in iter_records(rows):
        if "error" in row or not trusted_snippet(row, "3_macro"):
            continue
        body = str(row.get("body") or "")[:200]
        if not body.strip():
            continue
        output.append({**row, "title": str(row.get("title") or "")[:80], "body": body})
        if len(output) == 3:
            break
    return output


def macro_growth_signal(rows: Iterable[object]) -> str | None:
    usable = macro_growth_snippets(rows)
    return _macro_sentiment_rule()([cast(str, row["body"]) for row in usable]) if usable else None


def macro_growth_provenance(*, source_interface: str) -> _Raw:
    return {
        "origin": "derived",
        "source_interface": source_interface,
        "source_fields": ["web_search_snippets.growth_momentum"],
        "method": "pinned UZI fetch_macro.main._sentiment on nonempty search summaries",
        "host_extension": MACRO_GROWTH_VERSION,
        "hypothesis": True,
        "maximum_results": 3,
        "maximum_body_characters": 200,
    }


def native_macro_signals(snippets: _Topics, industry: str, target: date) -> _Raw:
    usable = {
        key: [
            r
            for r in rows
            if str(r.get("body") or "").strip()
            and (
                key not in {"rate_cycle", "us_rate", "fx_trend", "growth_momentum"}
                or trusted_snippet(r, "3_macro")
            )
        ]
        for key, rows in snippets.items()
    }
    if not any(usable.values()):
        return {}

    def search(query: str, **_: object) -> list[_Record]:
        key = next(
            (
                key
                for phrase, key in (
                    ("中国 利率 货币政策", "rate_cycle"),
                    ("美联储", "us_rate"),
                    ("人民币 汇率", "fx_trend"),
                    ("中美关系 贸易 制裁", "geo_risk"),
                    ("大宗商品 周期 CRB", "commodity"),
                )
                if phrase in query
            ),
            "industry_macro",
        )
        return usable.get(key, [])[:4]

    namespace: dict[str, object] = {
        "datetime": SimpleNamespace(now=lambda: datetime.combine(target, time.min)),
        "search_trusted": search,
        "search": search,
    }
    exec(compile_native_functions("fetch_macro.py", ("main",)), namespace)
    raw = cast(_NativeMain, namespace["main"])(industry)["data"]
    output = {
        key: raw[key] for key in ("rate_cycle", "fx_trend", "geo_risk", "commodity") if usable.get(key)
    }
    if usable.get("industry_macro"):
        output["industry_macro_impact"] = raw["industry_macro_impact"]
    growth = macro_growth_signal(usable.get("growth_momentum", []))
    if growth is not None:
        output["growth_momentum"] = growth
    return output


def native_similar_stocks(
    code: str, fetch_basic: Callable[[SimpleNamespace], _Record], *, top_n: int = 4
) -> _Raw:
    def parse(ticker: str) -> SimpleNamespace:
        full = tushare_code(ticker)
        return SimpleNamespace(full=full, code=full.split(".")[0], market="A")

    namespace: dict[str, object] = {"parse_ticker": parse, "ds": SimpleNamespace(fetch_basic=fetch_basic)}
    exec(
        compile_native_functions(
            "fetch_similar_stocks.py",
            ("_fetch_peer_basics", "main"),
            ("INDUSTRY_PEERS", "INDUSTRY_ALIASES"),
        ),
        namespace,
    )
    run = cast(Callable[..., dict[str, _Raw]], namespace["main"])
    return run(code, top_n=top_n)["data"]


@lru_cache(maxsize=1)
def _holders_rule() -> Callable[[Sequence[_Record]], str]:
    path = NATIVE / "fetch_capital_flow.py"
    tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    main = next(n for n in tree.body if isinstance(n, ast.FunctionDef) and n.name == "main")
    rule = next(n for n in main.body if isinstance(n, ast.FunctionDef) and n.name == "_holders_trend")
    namespace: dict[str, object] = {}
    exec(compile(ast.Module(body=[rule], type_ignores=[]), str(path), "exec"), namespace)
    return cast(Callable[[Sequence[_Record]], str], namespace["_holders_trend"])


def native_holders_trend(rows: Sequence[_Record]) -> str | None:
    # The pinned rule compares just the two endpoints and fills missing counts with zero.
    if len(rows) < 2:
        return None
    for row in (rows[0], rows[-1]):
        if to_positive_float(str(row.get("股东户数")).replace(",", "")) is None:
            return None
    return _holders_rule()(rows)
