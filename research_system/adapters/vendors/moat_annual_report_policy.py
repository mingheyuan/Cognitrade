"""CNINFO annual-report moat derivation & no-fake-default-5 score guard for 14_moat.

Uses each issuer's latest PIT-visible annual report 《核心竞争力分析》 to extract
authoritative primary evidence for intangible / switching / network / scale without
relying on DDGS, and fixes native fetch_moat.py's silent default-5 score bug for
unevidenced moat dimensions.
"""
from __future__ import annotations

import ast
import re
from copy import deepcopy
from functools import lru_cache
from pathlib import Path
from typing import Any

from pypdf.errors import DependencyError, PyPdfError

from research_system.adapters.vendors.provider_execution import (
    RESPONSE_ERRORS,
    record_source_failure,
)
from research_system.common.records import parse_optional_record

POLICY = "moat-cninfo-annual-report-v1"

MOAT_DIMENSIONS = ("intangible", "switching", "network", "scale")

MOAT_SECTION_TERMS: dict[str, tuple[str, ...]] = {
    "intangible": ("专利", "核心技术", "技术壁垒", "自主", "研发投入", "知识产权", "品牌", "创新"),
    "switching": ("客户", "深度绑定", "粘性", "转换成本", "认证", "长期合作", "服务体系", "生态化"),
    "network": ("平台", "生态", "网络", "协同", "并购", "全系列", "多产品"),
    "scale": ("市场份额", "行业地位", "规模", "龙头", "前列", "领先", "百亿", "引领", "第一"),
}

MOAT_KEYWORDS: dict[str, tuple[list[str], list[str]]] = {
    "intangible": (["专利", "核心技术", "自主", "垄断", "独家", "行业领先", "国产替代", "技术壁垒", "前列"], ["模仿", "同质", "无差异"]),
    "switching": (["绑定", "独家", "长期合作", "认证", "唯一", "二供", "一供", "粘性", "深度"], ["易替换", "议价弱"]),
    "network": (["平台", "生态", "网络", "用户基数", "协同"], ["单点", "无网络"]),
    "scale": (["龙头", "第一", "领先", "最大", "份额", "国产替代", "前列", "百亿", "引领"], ["追赶", "落后", "份额低"]),
}


@lru_cache(maxsize=1)
def _native_evaluate():
    path = Path(__file__).resolve().parents[3] / "domain_packs/finance_ashare/vendor/uzi_3_9_2/scripts/fetch_moat.py"
    tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    fn = next(n for n in tree.body if isinstance(n, ast.FunctionDef) and n.name == "_evaluate")
    ns: dict[str, Any] = {}
    exec(compile(ast.Module(body=[fn], type_ignores=[]), str(path), "exec"), ns)
    return ns["_evaluate"]


def _extract_paragraphs(text: str, terms: tuple[str, ...], *, max_excerpts: int = 3) -> list[str]:
    if not text:
        return []
    # Split on logical paragraph breaks (numbered items or sentence clusters).
    normalized = re.sub(r"\r\n?", "\n", text)
    # Rejoin mid-sentence PDF line wraps while preserving numbered headings and blank lines.
    paragraphs: list[str] = []
    buf: list[str] = []
    for line in normalized.split("\n"):
        s = line.strip()
        if not s or re.fullmatch(r"\d{1,3}", s) or s.endswith("年度报告全文"):
            continue
        if re.match(r"^(?:[1-9][\.、．]|[（(][一二三四五六七八九十\d]+[）)]|[一二三四五六七八九十]+[、\.．])", s):
            if buf:
                paragraphs.append("".join(buf))
                buf = []
            buf.append(s)
        else:
            buf.append(s)
            if s.endswith(("。", "；")) and sum(len(x) for x in buf) >= 120:
                paragraphs.append("".join(buf))
                buf = []
    if buf:
        paragraphs.append("".join(buf))

    hits = []
    for para in paragraphs:
        score = sum(1 for t in terms if t in para)
        if score > 0:
            hits.append((score, para))
    hits.sort(key=lambda item: (-item[0], -len(item[1])))
    return [p[:320] for _, p in hits[:max_excerpts]]


def sanitize_moat_scores(data: dict[str, Any]) -> dict[str, Any]:
    """Never emit fake default 5/10 scores for unevidenced moat dimensions."""
    result = deepcopy(data)
    evidence = result.get("scores_evidence")
    scores = result.get("scores")
    if isinstance(evidence, dict) and isinstance(scores, dict):
        cleaned = {k: v for k, v in scores.items() if evidence.get(k) is True and v is not None}
        unassessed = [k for k in MOAT_DIMENSIONS if evidence.get(k) is not True]
        result["scores"] = cleaned
        result["scores_available"] = bool(cleaned)
        result["scores_unassessed"] = unassessed
        if unassessed and cleaned:
            result["scores_note"] = f"已基于证据评估 {len(cleaned)}/4 项护城河；未评估维度（{', '.join(unassessed)}）不填默认5分。"
    return result


def build_moat_from_annual_report(report: dict[str, Any]) -> dict[str, Any]:
    core = report.get("core_competitiveness") or {}
    text = str(core.get("text") or "").strip()
    if not text:
        return {}

    evaluate = _native_evaluate()
    snippets: dict[str, list[dict[str, Any]]] = {}
    evidence: dict[str, bool] = {}
    scores: dict[str, int] = {}
    descriptions: dict[str, str] = {}

    title = str(report.get("title") or "年度报告")
    url = str(report.get("url") or "")
    published_at = str(report.get("published_at") or "")
    pages = list(core.get("pages") or [])

    for dim in MOAT_DIMENSIONS:
        excerpts = _extract_paragraphs(text, MOAT_SECTION_TERMS[dim], max_excerpts=2)
        snippets[dim] = [
            {
                "title": f"{title} · 核心竞争力分析",
                "body": ex,
                "url": url,
                "published_at": published_at,
                "pages": pages,
                "source": "cninfo_annual_report",
            }
            for ex in excerpts
        ]
        combined = " ".join(excerpts).strip()
        has_ev = bool(combined)
        evidence[dim] = has_ev
        if has_ev:
            pos_kws, neg_kws = MOAT_KEYWORDS[dim]
            scores[dim] = evaluate(combined, pos_kws, neg_kws)
            descriptions[dim] = excerpts[0][:220]
        else:
            descriptions[dim] = "—"

    unassessed = [k for k in MOAT_DIMENSIONS if not evidence[k]]
    return {
        **descriptions,
        "scores": scores,
        "scores_available": bool(scores),
        "scores_evidence": evidence,
        "scores_unassessed": unassessed,
        "scores_note": (
            None
            if not unassessed
            else f"已基于年报《核心竞争力分析》评估 {len(scores)}/4 项；未检索到证据的维度（{', '.join(unassessed)}）保持未评估，不填默认5分。"
        ),
        "web_search_snippets": snippets,
        "moat_framework": ["intangible", "switching", "network", "scale", "efficient_scale"],
        "moat_evidence_basis": {
            "policy": POLICY,
            "source": "cninfo_annual_report",
            "report_title": title,
            "report_year": report.get("report_year"),
            "published_at": published_at,
            "url": url,
            "pages": pages,
            "evaluated_dimensions": [k for k in MOAT_DIMENSIONS if evidence[k]],
            "unassessed_dimensions": unassessed,
        },
    }


def complete_moat_from_annual_report(result: Any, ticker: str, *, as_of_date=None) -> Any:
    """Enrich 14_moat from PIT-visible CNINFO annual report and guard against fake-5 scores."""
    envelope = parse_optional_record(result)
    if envelope is None or envelope.get("error") or envelope.get("_timeout"):
        return result
    data = parse_optional_record(envelope.get("data"))
    if data is None:
        return result

    raw = str(ticker or "").strip().upper()
    if not re.fullmatch(r"(?:[03648]\d{5}|920\d{3})(?:\.(?:SH|SZ|BJ))?", raw):
        return {**result, "data": sanitize_moat_scores(data)}

    # If all 4 forces already have valid evidence, just apply the no-fake-5 sanitizer.
    already_complete = all(
        str(data.get(k) or "").strip() not in ("", "—", "N/A")
        for k in MOAT_DIMENSIONS
    ) and bool(data.get("scores"))
    if already_complete:
        return {**result, "data": sanitize_moat_scores(data)}

    from research_system.adapters.vendors.cninfo_annual_report import (
        fetch_latest_annual_report,
    )
    try:
        report = fetch_latest_annual_report(ticker, as_of_date=as_of_date)
    except (*RESPONSE_ERRORS, PyPdfError, DependencyError) as exc:
        record_source_failure("cninfo.annual", exc)
        return {
            **result,
            "data": sanitize_moat_scores(data),
            "_source_trace": list(result.get("_source_trace") or []) + [{
                "provider_id": "cninfo_annual_report_moat", "source_id": "cninfo",
                "status": "provider_unavailable", "error_type": type(exc).__name__,
            }],
        }

    if not report:
        return {**result, "data": sanitize_moat_scores(data)}

    derived = build_moat_from_annual_report(report)
    if not derived:
        return {**result, "data": sanitize_moat_scores(data)}

    merged = deepcopy(data)
    sources = dict(result.get("field_sources") or {})
    prov = {
        "provider": "cninfo_annual_report_moat",
        "origin": "derived",
        "policy": POLICY,
        "report_title": report.get("title"),
        "published_at": report.get("published_at"),
        "url": report.get("url"),
    }
    for key in (*MOAT_DIMENSIONS, "scores", "scores_available", "scores_evidence", "scores_unassessed", "scores_note", "web_search_snippets", "moat_framework", "moat_evidence_basis"):
        val = derived.get(key)
        if key in MOAT_DIMENSIONS:
            if str(merged.get(key) or "").strip() in ("", "—", "N/A") and str(val or "").strip() not in ("", "—"):
                merged[key] = val
                sources[key] = prov
        elif key == "scores":
            if val:
                merged["scores"] = val
                sources["scores"] = prov
        elif key == "web_search_snippets":
            if val and not merged.get("web_search_snippets"):
                merged["web_search_snippets"] = val
                sources["web_search_snippets"] = prov
        elif val is not None:
            merged[key] = val

    merged = sanitize_moat_scores(merged)
    return {
        **result,
        "data": merged,
        "field_sources": sources,
        "_source_trace": list(result.get("_source_trace") or []) + [{
            "provider_id": "cninfo_annual_report_moat", "source_id": "cninfo",
            "status": "available", "report_title": report.get("title"),
            "published_at": report.get("published_at"),
        }],
    }
