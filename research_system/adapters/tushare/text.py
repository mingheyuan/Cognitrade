"""Dated source text for native policy, event and sentiment dimensions.

Tushare's text interfaces have independent permissions and different row caps.
Return observed evidence only; permissions, truncation and relevance filtering
never establish a complete/verified-empty policy, news or sentiment universe.
"""

from __future__ import annotations

import html
import json
import re
from collections.abc import Iterator, Mapping
from datetime import date, datetime, time, timedelta, timezone
from typing import Protocol, cast

from research_system.adapters.tushare.native_rules import (
    MACRO_GROWTH_TERMS,
    macro_growth_provenance,
    macro_growth_snippets,
    native_event_signals,
    native_macro_signals,
    native_policy_signals,
)
from research_system.adapters.tushare.queries import Rows, RowSource
from research_system.adapters.tushare.sentiment import (
    Popularity,
    Snippet,
    project_sentiment,
)
from research_system.adapters.vendors.tushare_dimension_router import DimensionQueries


class TextQueries(RowSource, Protocol):
    target: date
    errors: list[dict[str, str]]


_Row = dict[str, object]
_DependencyMap = Mapping[str, object] | None
_CHINA = timezone(timedelta(hours=8))
_MAX_WINDOW_QUERIES = 4


def _parse_timestamp(value: object) -> datetime | None:
    text = str(value or "").strip()
    if not text:
        return None
    try:
        if re.fullmatch(r"\d{8}", text):
            stamp = datetime.strptime(text, "%Y%m%d").replace(tzinfo=_CHINA)
        else:
            raw = text.replace("Z", "+00:00")
            parsed = datetime.fromisoformat(raw)
            stamp = parsed.replace(tzinfo=_CHINA) if parsed.tzinfo is None else parsed.astimezone(_CHINA)
    except (ValueError, TypeError):
        # A malformed publication date cannot establish when evidence was available.
        stamp = None
    return stamp


def _error(q: TextQueries, api: str, kind: str) -> None:
    item = {"api": api, "error_type": kind}
    if item not in q.errors:
        q.errors.append(item)


def fetch_bounded_rows(
    q: TextQueries, api: str, *, days: int, cap: int, timed: bool = False, **params: object
) -> Rows:
    """Split saturated date windows, bounded by both q's deadline and 4 calls.

    These APIs document time-range iteration, not a common offset protocol.
    Preserve partial evidence on a capped response and explicitly record it.
    """
    start, end = q.target - timedelta(days=days - 1), q.target
    pending = [(start, end)]
    rows: Rows = []
    queries = 0
    while pending and queries < _MAX_WINDOW_QUERIES:
        left, right = pending.pop(0)
        fmt = "%Y-%m-%d" if timed else "%Y%m%d"
        before = len(q.errors)
        page = q.rows(
            api,
            optional=True,
            start_date=left.strftime(fmt) + (" 00:00:00" if timed else ""),
            end_date=right.strftime(fmt) + (" 23:59:59" if timed else ""),
            **params,
        )
        queries += 1
        if isinstance(q, DimensionQueries):
            rows.extend(page)
        else:
            # External text sources can mix non-record values with usable rows.
            rows.extend(row for row in page if isinstance(row, dict))
        if len(q.errors) > before:
            break
        if len(page) >= cap:
            if left == right:
                _error(q, api, "ResponseTruncated")
            else:
                midpoint = left + (right - left) // 2
                pending[0:0] = [(midpoint + timedelta(days=1), right), (left, midpoint)]
    if pending:
        _error(q, api, "ResponseTruncated")
    unique = {json.dumps(row, sort_keys=True, ensure_ascii=False, default=str): row for row in rows}
    return list(unique.values())


def _visible(rows: Rows, q: TextQueries, *, date_fields: tuple[str, ...], days: int) -> Rows:
    lower = datetime.combine(q.target - timedelta(days=days - 1), time.min, _CHINA)
    upper = datetime.combine(q.target, time.max, _CHINA)
    # Injected text sources can supply only a target day.
    explicit_cutoff = q.cutoff_at if isinstance(q, DimensionQueries) else getattr(q, "cutoff_at", None)
    if explicit_cutoff is not None:
        parsed_cutoff = _parse_timestamp(explicit_cutoff)
        if parsed_cutoff is None:
            _error(q, "text_visibility", "InvalidCutoff")
            return []
        upper = min(upper, parsed_cutoff)
    visible: Rows = []
    for row in rows:
        # If a separate publication/reply time exists it must also be visible;
        # a past event/question date cannot make a future answer available.
        stamps = [_parse_timestamp(row.get(field)) for field in date_fields if row.get(field)]
        if not stamps or any(stamp is None for stamp in stamps):
            continue
        published = max(cast(list[datetime], stamps))
        if lower <= published <= upper:
            visible.append({**row, "_published_at": published.isoformat()})
    return sorted(visible, key=lambda row: cast(str, row["_published_at"]), reverse=True)


def _context_views(value: object) -> Iterator[_Row]:
    if isinstance(value, dict):
        yield value
        for key in ("data", "facts", "market_overview", "_uzi_raw_result", "raw"):
            yield from _context_views(value.get(key))


def extract_text_context(dependencies: _DependencyMap) -> dict[str, str]:
    result: dict[str, str] = {}
    if dependencies is None:
        return result
    candidates = [dependencies.get(key) for key in ("0_basic", "market", "basic", "7_industry", "industry")]
    for candidate in candidates:
        for value in _context_views(candidate):
            for dest, keys in (
                ("name", ("name", "security_name", "full_name")),
                ("industry", ("industry",)),
            ):
                for key in keys:
                    text = value.get(key)
                    if isinstance(text, str) and text.strip() and text.strip() not in {"综合", "—", "--"}:
                        result.setdefault(dest, text.strip())
    return result


def _parse_html(value: object) -> str:
    return html.unescape(re.sub(r"<[^>]+>", " ", str(value or ""))).strip()


def _parse_snippet(row: _Row, *, source: str, title: str = "", body: str = "") -> Snippet:
    return {
        "date": cast(str, row["_published_at"]),
        "title": title or str(row.get("title") or ""),
        "body": body,
        "url": str(row.get("url") or ""),
        "source": source,
    }


def _matches_stock(row: _Row, code: str) -> bool:
    raw = str(row.get("ts_code") or row.get("symbol") or "").upper()
    return raw == code.upper() or raw == code.split(".", maxsplit=1)[0]


def _news(q: TextQueries, code: str, names: list[str]) -> list[Snippet]:
    rows = fetch_bounded_rows(
        q, "news", days=7, cap=1500, timed=True, src="cls", fields="datetime,title,content,channels"
    )
    rows = _visible(rows, q, date_fields=("datetime",), days=7)
    code_pattern = re.compile(r"(?<!\d)" + re.escape(code.split(".", maxsplit=1)[0]) + r"(?!\d)")
    result = []
    for row in rows:
        text = str(row.get("title") or "") + " " + str(row.get("content") or "")
        if not code_pattern.search(text) and not any(name and name in text for name in names):
            continue
        result.append(
            _parse_snippet(row, source="tushare.news:cls", body=str(row.get("content") or "")[:2000])
        )
    return result


def _policy(q: TextQueries, dependencies: _DependencyMap) -> _Row:
    rows = fetch_bounded_rows(
        q, "npr", days=365, cap=500, timed=True, fields="pubtime,title,url,content_html,pcode,puborg,ptype"
    )
    rows = _visible(rows, q, date_fields=("pubtime",), days=365)
    industry = extract_text_context(dependencies).get("industry")
    if not industry:
        if rows:
            _error(q, "npr", "IndustryContextMissing")
        return {}
    documents: Rows = []
    for row in rows:
        body = _parse_html(row.get("content_html"))
        if industry not in str(row.get("title") or "") + body:
            continue
        documents.append(
            {
                **_parse_snippet(row, source="tushare.npr", body=body[:4000]),
                "document_code": row.get("pcode"),
                "issuer": row.get("puborg"),
                "category": row.get("ptype"),
                "matched_industry": industry,
            }
        )
    if not documents:
        return {}
    snippets = {"policy_dir": documents[:20]}
    for field, words in (
        ("subsidy", ("补贴", "税收", "免税", "财政")),
        ("monitoring", ("监管", "合规", "处罚", "监督")),
        ("anti_trust", ("反垄断", "公平竞争")),
    ):
        selected = [
            row
            for row in documents
            if any(word in cast(str, row["title"]) + cast(str, row["body"]) for word in words)
        ]
        if selected:
            snippets[field] = selected[:20]
    # Keyword grouping locates documents, it does not assess legal validity,
    # applicability, policy direction or an investment effect.
    signals = native_policy_signals(snippets, industry, q.target)
    result: _Row = {
        "snippets": snippets,
        "policy_documents": documents[:50],
        "industry": industry,
        "policy_evidence_basis": "published documents with literal industry match; native keyword heuristic is not a legal or investment conclusion",
        **signals,
    }
    if signals:
        result["_field_provenance"] = {
            field: {
                "origin": "derived",
                "source_interface": "npr",
                "source_fields": ["content_html", "pubtime", "url"],
                "method": "pinned UZI fetch_policy.main on trusted-domain real bodies",
                "hypothesis": True,
            }
            for field in signals
        }
    return result


def _events(q: TextQueries, code: str, dependencies: _DependencyMap) -> _Row:
    rows = fetch_bounded_rows(
        q, "anns_d", days=180, cap=2000, ts_code=code, fields="ts_code,ann_date,rec_time,name,title,url"
    )
    rows = _visible(rows, q, date_fields=("ann_date", "rec_time"), days=180)
    rows = [row for row in rows if _matches_stock(row, code) and row.get("title")]
    notices = [_parse_snippet(row, source="tushare.anns_d") for row in rows]
    names = [str(row.get("name") or "") for row in rows[:5]]
    names.append(extract_text_context(dependencies).get("name", ""))
    news = _news(q, code, names)
    if not notices and not news:
        return {}
    data: _Row = {}
    if notices:
        data.update(recent_notices=notices[:20], disclosures_count=len(notices))
    if news:
        data.update(
            recent_news=news[:10], news_count=len(news), recent_news_label=f"{len(news)} 条已取得新闻"
        )
    unique = {(row["date"], row["title"]): row for row in notices + news}
    timeline = sorted(unique.values(), key=lambda row: row["date"], reverse=True)
    data["event_timeline"] = [f"{row['date'][:10]} · {row['title']}" for row in timeline[:30]]
    data["event_evidence_scope"] = (
        "180-day announcements and 7-day CLS news; observed records, not a complete event universe"
    )
    signals = native_event_signals(notices)
    data.update(signals)
    if notices:
        truncated = any(err.get("api") == "anns_d" for err in q.errors)
        data["events_query_coverage"] = {
            "provider": "tushare.anns_d",
            "start": (q.target - timedelta(days=179)).isoformat(),
            "end": q.target.isoformat(),
            "window_days": 180,
            "catalog_complete": not truncated,
            "total_announcements": len(notices),
            "fetched_count": len(notices),
            "evaluated_sample_count": min(len(notices), 20),
            "signal_extraction_method": "pinned_uzi_fetch_events_title_keywords",
            "signal_extraction_complete": not truncated,
            "absence_scope": "no matching title in top-20 observed disclosures, not proof of no company event/risk",
        }
    if signals:
        data["_field_provenance"] = {
            field: {
                "origin": "derived",
                "source_interface": "anns_d",
                "source_fields": ["title", "ann_date", "rec_time"],
                "method": "pinned UZI disclosure-title keyword heuristic; first 20 observed notices",
                "hypothesis": True,
                "absence_scope": "no matching title in observed sample, not proof of no company risk",
            }
            for field in signals
        }
    return data


def _macro_topics(api: str, text: str, industry: str) -> list[str]:
    topics = []
    if api == "monetary_policy" or any(word in text for word in ("货币政策", "降息", "加息", "政策利率")):
        topics.append("rate_cycle")
    if "美联储" in text:
        topics.append("us_rate")
    if "人民币" in text and "汇率" in text:
        topics.append("fx_trend")
    if any(word in text for word in ("中美关系", "贸易制裁", "地缘政治", "出口管制")):
        topics.append("geo_risk")
    if any(word in text for word in ("大宗商品", "CRB", "商品周期")):
        topics.append("commodity")
    if any(word.lower() in text.lower() for word in MACRO_GROWTH_TERMS):
        topics.append("growth_momentum")
    if industry and industry in text and any(word in text for word in ("宏观", "政策", "利好", "利空")):
        topics.append("industry_macro")
    return topics


def collect_macro_evidence(q: TextQueries, dependencies: _DependencyMap = None) -> _Row:
    """Use dated text for native macro heuristics, independently of rates."""
    industry = extract_text_context(dependencies).get("industry", "")
    snippets: dict[str, Rows] = {}
    for api, date_field, fields in (
        ("monetary_policy", "pub_date", "pub_date,title,url,pdf_url,content_html"),
        ("npr", "pubtime", "pubtime,title,url,content_html,pcode,puborg,ptype"),
    ):
        rows = fetch_bounded_rows(
            q,
            api,
            days=365,
            cap=1000 if api == "monetary_policy" else 500,
            timed=api == "npr",
            fields=fields,
        )
        rows = _visible(rows, q, date_fields=(date_field,), days=365)
        for row in rows:
            body = _parse_html(row.get("content_html"))
            if not body.strip():
                continue
            item: _Row = dict(_parse_snippet(row, source=f"tushare.{api}", body=body[:12000]))
            text = str(row.get("title") or "") + " " + body
            for topic in _macro_topics(api, text, industry):
                snippets.setdefault(topic, []).append(item)
    if not snippets:
        return {}
    for key, values in snippets.items():
        unique = {(row["date"], row["title"], row["url"]): row for row in values}
        snippets[key] = sorted(unique.values(), key=lambda row: cast(str, row["date"]), reverse=True)[:4]
    if "growth_momentum" in snippets:
        snippets["growth_momentum"] = macro_growth_snippets(snippets["growth_momentum"])
    signals = native_macro_signals(snippets, industry, q.target)
    provenance: dict[str, _Row] = {
        field: {
            "origin": "derived",
            "source_interface": "monetary_policy+npr",
            "source_fields": ["content_html", "pub_date", "pubtime", "url"],
            "method": "pinned UZI fetch_macro.main with nonempty dated bodies and native trusted domains",
            "hypothesis": True,
        }
        for field in signals
    }
    if "growth_momentum" in signals:
        provenance["growth_momentum"] = {
            **macro_growth_provenance(source_interface="monetary_policy+npr"),
            "document_fields": ["content_html", "pub_date", "pubtime", "url"],
        }
    return {
        **signals,
        "web_search_snippets": snippets,
        "macro_text_basis": "dated TuShare documents; pinned native textual heuristic, not inferred from market prices",
        "_field_provenance": provenance,
    }


def _questions(q: TextQueries, code: str) -> tuple[str | None, list[Snippet]]:
    qa_snippets: list[Snippet] = []
    qa_api: str | None = None
    suffix = code.upper().rsplit(".", 1)[-1]
    if suffix in {"SH", "SZ"}:
        qa_api = "irm_qa_sh" if suffix == "SH" else "irm_qa_sz"
        rows = fetch_bounded_rows(
            q, qa_api, days=90, cap=3000, ts_code=code, fields="ts_code,name,trade_date,q,a,pub_time"
        )
        # Require an actual answer publication timestamp, not only question day.
        rows = _visible(
            [row for row in rows if row.get("pub_time")], q, date_fields=("trade_date", "pub_time"), days=90
        )
        rows = [row for row in rows if _matches_stock(row, code) and (row.get("q") or row.get("a"))]
        if rows:
            qa_snippets = [
                _parse_snippet(
                    row,
                    source=f"tushare.{qa_api}",
                    title=str(row.get("q") or "")[:300],
                    body=str(row.get("a") or "")[:2000],
                )
                for row in rows[:30]
            ]
    return qa_api, qa_snippets


def _rankings(q: TextQueries, code: str, api: str, raw: Rows) -> Popularity:
    if len(raw) >= 2000:
        _error(q, api, "ResponseTruncated")
    visible = _visible(raw, q, date_fields=("trade_date",), days=180)
    recent_start = (q.target - timedelta(days=29)).isoformat()
    recent: Rows = []
    extended: Rows = []
    for row in visible:
        if not _matches_stock(row, code):
            continue
        stamp = str(row.get("rank_time") or "")
        # Rank times historically filter on calendar day, independent of the trade-date cutoff.
        if stamp:
            published = _parse_timestamp(stamp if len(stamp) > 8 else f"{q.target.isoformat()} {stamp}")
            if published is None or published.date() > q.target:
                continue
        public = {key: value for key, value in row.items() if not key.startswith("_")}
        extended.append(public)
        if cast(str, row["_published_at"])[:10] >= recent_start:
            recent.append(dict(public))
    return Popularity(recent, extended)


def _sentiment(q: TextQueries, code: str, dependencies: _DependencyMap) -> _Row:
    context = extract_text_context(dependencies)
    qa_api, qa_snippets = _questions(q, code)
    dc_raw = q.rows("dc_hot", optional=True, ts_code=code, market="A股市场", hot_type="人气榜")
    dc = _rankings(q, code, "dc_hot", dc_raw)
    ths_raw = q.rows("ths_hot", optional=True, ts_code=code, market="热股")
    ths = _rankings(q, code, "ths_hot", ths_raw)
    news = _news(q, code, [context.get("name", "")])
    return project_sentiment(q.target, qa_api, qa_snippets, dc, ths, news)


def collect_text_dimension(
    dimension: str, q: TextQueries, code: str, dependencies: _DependencyMap = None, historical: bool = False
) -> _Row:
    """Return native field names for observed text without changing fallback."""
    del historical  # Every branch enforces the supplied target date, even today.
    if dimension == "13_policy":
        return _policy(q, dependencies)
    if dimension == "15_events":
        return _events(q, code, dependencies)
    if dimension == "17_sentiment":
        return _sentiment(q, code, dependencies)
    return {}


__all__ = [
    "collect_text_dimension",
    "extract_text_context",
    "fetch_bounded_rows",
]
