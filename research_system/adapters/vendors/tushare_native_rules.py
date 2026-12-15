"""Pinned UZI computations with all collection leaves supplied by the caller."""
from __future__ import annotations

import ast
from datetime import datetime, time
from functools import lru_cache
from pathlib import Path
from types import CodeType, SimpleNamespace
from urllib.parse import urlsplit


NATIVE = Path(__file__).resolve().parents[3] / "domain_packs/finance_ashare/vendor/uzi_3_9_2/scripts"
MACRO_GROWTH_VERSION = "macro-growth-keywords-v1"
MACRO_GROWTH_QUERY = "{year} 中国 {industry} 增长动能 PMI 社融 M2 需求 景气度"
MACRO_GROWTH_TERMS = ("增长动能", "成长动能", "PMI", "采购经理指数", "社融", "社会融资", "M2", "需求", "景气度")
MACRO_FIELDS = ("rate_cycle", "fx_trend", "geo_risk", "commodity", "growth_momentum")


def macro_evidence_status(result, *, check_material=True):
    """Replace empty-material defaults, while retaining evidenced native labels.

    This host policy intentionally overrides native _sentiment([]) == 中性.
    Missing labels remain empty for source merging, coverage and telemetry.
    Unrelated envelopes and explicit provider failures are left unchanged.
    """
    from copy import deepcopy
    from research_system.market_data.native_field_contracts import (
        EVIDENCE_INSUFFICIENT, native_empty_value, native_field_quality,
    )
    if not isinstance(result, dict) or result.get("error") or result.get("_timeout"):
        return result
    data = result.get("data")
    if not isinstance(data, dict) or not (
        isinstance(data.get("web_search_snippets"), dict)
        or "observations" in data or any(field in data for field in MACRO_FIELDS)
    ):
        return result
    value = deepcopy(result)
    data = value["data"]
    snippets = data.get("web_search_snippets")
    sources = dict(value.get("field_sources") or {})
    groups = {field: field for field in MACRO_FIELDS}
    if "industry_macro_impact" in data:
        groups["industry_macro_impact"] = "industry_macro"
    for field, group in groups.items():
        if check_material and isinstance(snippets, dict):
            rows = snippets.get(group, [])
            rows = rows if isinstance(rows, (list, tuple)) else []
            usable = [row for row in rows if isinstance(row, dict) and "error" not in row
                      and not row.get("_budget_exceeded") and str(row.get("body") or "")[:200].strip()
                      and (field not in {"rate_cycle", "fx_trend", "growth_momentum"}
                           or trusted_snippet(row, "3_macro"))][:3]
            missing = not usable or native_empty_value(data.get(field))
        else:
            # A provider conclusion without a declared search envelope is not
            # automatically an empty native search. Do not overwrite it.
            missing = native_empty_value(data.get(field))
        if missing:
            data[field] = EVIDENCE_INSUFFICIENT
            sources[field] = {"provider": "macro_evidence_policy", "origin": "derived",
                "evidence_status": "insufficient", "hypothesis": False,
                "method": "no usable material for this macro field",
                "source_fields": [f"web_search_snippets.{group}"]}
    if sources:
        value["field_sources"] = sources
    if not (value.get("_pipeline") or {}).get("quality") == "error":
        quality = native_field_quality("3_macro", {"raw": data})
        value.setdefault("_pipeline", {})
        value["_pipeline"].update(quality=quality["quality"], data_gaps=quality["data_gaps"])
    return value


@lru_cache(maxsize=None)
def compile_native_functions(
    filename: str, functions: tuple[str, ...], constants: tuple[str, ...] = ()
) -> CodeType:
    path = NATIVE / filename
    tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    selected = []
    for node in tree.body:
        if isinstance(node, ast.FunctionDef) and node.name in functions:
            selected.append(node)
        elif isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name) and node.target.id in constants:
            selected.append(node)
        elif isinstance(node, ast.Assign) and any(isinstance(t, ast.Name) and t.id in constants for t in node.targets):
            selected.append(node)
    if {n.name for n in selected if isinstance(n, ast.FunctionDef)} != set(functions):
        raise ValueError("pinned_native_functions_changed")
    return compile(ast.Module(body=selected, type_ignores=[]), str(path), "exec")


@lru_cache(maxsize=1)
def _event_code():
    path = NATIVE / "fetch_events.py"
    tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    main = next(n for n in tree.body if isinstance(n, ast.FunctionDef) and n.name == "main")
    start = next(i for i, n in enumerate(main.body) if isinstance(n, ast.Assign)
                 and any(isinstance(t, ast.Name) and t.id == "catalysts" for t in n.targets))
    body = []
    for node in main.body[start:]:
        if isinstance(node, ast.Return):
            break
        body.append(node)
    return compile(ast.Module(body=body, type_ignores=[]), str(path), "exec")


def native_event_signals(disclosures):
    """Return the exact native title-keyword results, including its 20/5 caps."""
    if not disclosures:
        return {}
    namespace = {"disclosures": disclosures}
    exec(_event_code(), namespace)
    return {"catalyst": namespace["catalysts"][:5], "warnings": namespace["warning_items"]}


@lru_cache(maxsize=1)
def _trusted_domains():
    namespace = {}
    exec(compile_native_functions("lib/web_search.py", (), ("TRUSTED_DOMAINS_BY_DIM",)), namespace)
    return namespace["TRUSTED_DOMAINS_BY_DIM"]


def trusted_snippet(row, dimension):
    try:
        host = (urlsplit(str(row.get("url") or "")).hostname or "").lower()
    except ValueError:
        return False
    return any(host == domain or host.endswith("." + domain) for domain in _trusted_domains().get(dimension, ()))


def native_policy_signals(snippets, industry, target):
    usable = {key: [r for r in rows if str(r.get("body") or "").strip() and trusted_snippet(r, "13_policy")]
              for key, rows in snippets.items()}
    if not any(usable.values()):
        return {}
    def search(query, **_):
        key = "subsidy" if "政府补贴 税收优惠" in query else "monitoring" if "监管 合规 风险" in query else "anti_trust" if "反垄断 调查" in query else "policy_dir"
        return usable.get(key, [])[:4]
    namespace = {"datetime": SimpleNamespace(now=lambda: datetime.combine(target, time.min)),
                 "search_trusted": search, "_fetch_cfachina_titles": lambda **_: []}
    exec(compile_native_functions("fetch_policy.py", ("main",)), namespace)
    raw = namespace["main"](industry)["data"]
    # An unavailable category must stay absent; native's placeholders are not
    # observations and must not suppress lower-priority provider evidence.
    return {key: raw[key] for key in ("policy_dir", "subsidy", "monitoring", "anti_trust")
            if usable.get(key) and raw.get(key) not in (None, "", "—")}


@lru_cache(maxsize=1)
def _macro_sentiment_rule():
    """Reuse the pinned nested rule for the host's additional macro field."""
    path = NATIVE / "fetch_macro.py"
    tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    main = next(node for node in tree.body if isinstance(node, ast.FunctionDef) and node.name == "main")
    rule = next(node for node in main.body if isinstance(node, ast.FunctionDef) and node.name == "_sentiment")
    namespace = {}
    exec(compile(ast.Module(body=[rule], type_ignores=[]), str(path), "exec"), namespace)
    return namespace["_sentiment"]


def macro_growth_snippets(rows):
    """Use the native three-result/200-character summary limits; no empty defaults."""
    output = []
    for row in rows:
        if not isinstance(row, dict) or "error" in row or not trusted_snippet(row, "3_macro"):
            continue
        body = str(row.get("body") or "")[:200]
        if not body.strip():
            continue
        output.append({**row, "title": str(row.get("title") or "")[:80], "body": body})
        if len(output) == 3:
            break
    return output


def macro_growth_signal(rows):
    usable = macro_growth_snippets(rows)
    return _macro_sentiment_rule()([row["body"] for row in usable]) if usable else None


def macro_growth_provenance(*, source_interface):
    return {"origin": "derived", "source_interface": source_interface,
            "source_fields": ["web_search_snippets.growth_momentum"],
            "method": "pinned UZI fetch_macro.main._sentiment on nonempty search summaries",
            "host_extension": MACRO_GROWTH_VERSION, "hypothesis": True,
            "maximum_results": 3, "maximum_body_characters": 200}


def native_macro_signals(snippets, industry, target):
    usable = {key: [r for r in rows if str(r.get("body") or "").strip()
                   and (key not in {"rate_cycle", "us_rate", "fx_trend", "growth_momentum"} or trusted_snippet(r, "3_macro"))]
              for key, rows in snippets.items()}
    if not any(usable.values()):
        return {}
    def search(query, **_):
        key = "rate_cycle" if "中国 利率 货币政策" in query else "us_rate" if "美联储" in query else "fx_trend" if "人民币 汇率" in query else "geo_risk" if "中美关系 贸易 制裁" in query else "commodity" if "大宗商品 周期 CRB" in query else "industry_macro"
        return usable.get(key, [])[:4]
    namespace = {"datetime": SimpleNamespace(now=lambda: datetime.combine(target, time.min)), "search_trusted": search, "search": search}
    exec(compile_native_functions("fetch_macro.py", ("main",)), namespace)
    raw = namespace["main"](industry)["data"]
    output = {key: raw[key] for key in ("rate_cycle", "fx_trend", "geo_risk", "commodity") if usable.get(key)}
    if usable.get("industry_macro"):
        output["industry_macro_impact"] = raw["industry_macro_impact"]
    growth = macro_growth_signal(usable.get("growth_momentum", []))
    if growth is not None:
        output["growth_momentum"] = growth
    return output


def native_similar_stocks(code, fetch_basic, *, top_n=4):
    from .tushare_utils import tushare_code

    def parse(ticker):
        full = tushare_code(ticker)
        return SimpleNamespace(full=full, code=full.split(".")[0], market="A")
    namespace = {"parse_ticker": parse, "ds": SimpleNamespace(fetch_basic=fetch_basic)}
    exec(compile_native_functions("fetch_similar_stocks.py", ("_fetch_peer_basics", "main"), ("INDUSTRY_PEERS", "INDUSTRY_ALIASES")), namespace)
    return namespace["main"](code, top_n=top_n)["data"]


@lru_cache(maxsize=1)
def _holders_rule():
    path = NATIVE / "fetch_capital_flow.py"
    tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    main = next(n for n in tree.body if isinstance(n, ast.FunctionDef) and n.name == "main")
    rule = next(n for n in main.body if isinstance(n, ast.FunctionDef) and n.name == "_holders_trend")
    namespace = {}
    exec(compile(ast.Module(body=[rule], type_ignores=[]), str(path), "exec"), namespace)
    return namespace["_holders_trend"]


def native_holders_trend(rows):
    # Native's label describes a first/last comparison, not a monotonicity
    # test. Missing observations must not enter its default-zero branch.
    import math
    if len(rows) < 2:
        return None
    for row in (rows[0], rows[-1]):
        try:
            value = float(str(row.get("股东户数")).replace(",", ""))
            if not math.isfinite(value) or value <= 0:
                return None
        except (ValueError, TypeError):
            return None
    return _holders_rule()(rows)
