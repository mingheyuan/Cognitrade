"""Dated source text for native policy, event and sentiment dimensions.

Tushare's text interfaces have independent permissions and different row caps.
Return observed evidence only; permissions, truncation and relevance filtering
never establish a complete/verified-empty policy, news or sentiment universe.
"""
from __future__ import annotations

import html
import json
import re
from datetime import date, datetime, time, timedelta, timezone
from typing import Any


_CHINA = timezone(timedelta(hours=8))
_MAX_WINDOW_QUERIES = 4


def _timestamp(value: Any) -> datetime | None:
    text = str(value or "").strip()
    if not text:
        return None
    try:
        if re.fullmatch(r"\d{8}", text):
            return datetime.strptime(text, "%Y%m%d").replace(tzinfo=_CHINA)
        parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
        return parsed.replace(tzinfo=_CHINA) if parsed.tzinfo is None else parsed.astimezone(_CHINA)
    except (ValueError, TypeError):
        return None


def _error(q, api: str, kind: str) -> None:
    item = {"api": api, "error_type": kind}
    if item not in q.errors:
        q.errors.append(item)


def fetch_bounded_rows(q, api: str, *, days: int, cap: int, timed: bool = False, **params) -> list[dict]:
    """Split saturated date windows, bounded by both q's deadline and 4 calls.

    These APIs document time-range iteration, not a common offset protocol.
    Preserve partial evidence on a capped response and explicitly record it.
    """
    start, end = q.target - timedelta(days=days - 1), q.target
    pending = [(start, end)]
    rows, queries = [], 0
    while pending and queries < _MAX_WINDOW_QUERIES:
        left, right = pending.pop(0)
        fmt = "%Y-%m-%d" if timed else "%Y%m%d"
        before = len(q.errors)
        page = q.rows(api, optional=True,
                      start_date=left.strftime(fmt) + (" 00:00:00" if timed else ""),
                      end_date=right.strftime(fmt) + (" 23:59:59" if timed else ""), **params)
        queries += 1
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


def _visible(rows: list[dict], q, *, date_fields: tuple[str, ...], days: int) -> list[dict]:
    lower = datetime.combine(q.target - timedelta(days=days - 1), time.min, _CHINA)
    upper = datetime.combine(q.target, time.max, _CHINA)
    explicit_cutoff = getattr(q, "cutoff_at", None)
    if explicit_cutoff is not None:
        parsed_cutoff = _timestamp(explicit_cutoff)
        if parsed_cutoff is None:
            _error(q, "text_visibility", "InvalidCutoff")
            return []
        upper = min(upper, parsed_cutoff)
    visible = []
    for row in rows:
        # If a separate publication/reply time exists it must also be visible;
        # a past event/question date cannot make a future answer available.
        stamps = [_timestamp(row.get(field)) for field in date_fields if row.get(field)]
        if not stamps or any(stamp is None for stamp in stamps):
            continue
        published = max(stamps)
        if lower <= published <= upper:
            visible.append({**row, "_published_at": published.isoformat()})
    return sorted(visible, key=lambda row: row["_published_at"], reverse=True)


def extract_text_context(dependencies: dict | None) -> dict:
    def views(value):
        if not isinstance(value, dict):
            return
        yield value
        for key in ("data", "facts", "market_overview", "_uzi_raw_result", "raw"):
            yield from views(value.get(key))
    result = {}
    dependencies = dependencies or {}
    candidates = [dependencies.get(key) for key in ("0_basic", "market", "basic", "7_industry", "industry")]
    for candidate in candidates:
        for value in views(candidate):
            for dest, keys in (("name", ("name", "security_name", "full_name")), ("industry", ("industry",))):
                for key in keys:
                    text = value.get(key)
                    if isinstance(text, str) and text.strip() and text.strip() not in {"综合", "—", "--"}:
                        result.setdefault(dest, text.strip())
    return result


def _plain(value: Any) -> str:
    return html.unescape(re.sub(r"<[^>]+>", " ", str(value or ""))).strip()


def _snippet(row: dict, *, source: str, title: str = "", body: str = "") -> dict:
    return {"date": row["_published_at"], "title": title or str(row.get("title") or ""),
            "body": body, "url": str(row.get("url") or ""), "source": source}


def _matches_stock(row: dict, code: str) -> bool:
    raw = str(row.get("ts_code") or row.get("symbol") or "").upper()
    return raw == code.upper() or raw == code.split(".")[0]


def _news(q, code: str, names: list[str]) -> list[dict]:
    rows = fetch_bounded_rows(q, "news", days=7, cap=1500, timed=True, src="cls",
                         fields="datetime,title,content,channels")
    rows = _visible(rows, q, date_fields=("datetime",), days=7)
    code_pattern = re.compile(r"(?<!\d)" + re.escape(code.split(".")[0]) + r"(?!\d)")
    result = []
    for row in rows:
        text = str(row.get("title") or "") + " " + str(row.get("content") or "")
        if not code_pattern.search(text) and not any(name and name in text for name in names):
            continue
        result.append(_snippet(row, source="tushare.news:cls", body=str(row.get("content") or "")[:2000]))
    return result


def _policy(q, dependencies) -> dict:
    rows = fetch_bounded_rows(q, "npr", days=365, cap=500, timed=True,
                         fields="pubtime,title,url,content_html,pcode,puborg,ptype")
    rows = _visible(rows, q, date_fields=("pubtime",), days=365)
    industry = extract_text_context(dependencies).get("industry")
    if not industry:
        if rows:
            _error(q, "npr", "IndustryContextMissing")
        return {}
    documents = []
    for row in rows:
        body = _plain(row.get("content_html"))
        if industry not in str(row.get("title") or "") + body:
            continue
        documents.append({**_snippet(row, source="tushare.npr", body=body[:4000]),
                          "document_code": row.get("pcode"), "issuer": row.get("puborg"),
                          "category": row.get("ptype"), "matched_industry": industry})
    if not documents:
        return {}
    snippets = {"policy_dir": documents[:20]}
    for field, words in (("subsidy", ("补贴", "税收", "免税", "财政")),
                         ("monitoring", ("监管", "合规", "处罚", "监督")),
                         ("anti_trust", ("反垄断", "公平竞争"))):
        selected = [row for row in documents if any(word in row["title"] + row["body"] for word in words)]
        if selected:
            snippets[field] = selected[:20]
    # Keyword grouping locates documents, it does not assess legal validity,
    # applicability, policy direction or an investment effect.
    from ..tushare.native_rules import native_policy_signals
    signals = native_policy_signals(snippets, industry, q.target)
    result = {"snippets": snippets, "policy_documents": documents[:50], "industry": industry,
              "policy_evidence_basis": "published documents with literal industry match; native keyword heuristic is not a legal or investment conclusion",
              **signals}
    if signals:
        result["_field_provenance"] = {field: {"origin": "derived", "source_interface": "npr",
            "source_fields": ["content_html", "pubtime", "url"], "method": "pinned UZI fetch_policy.main on trusted-domain real bodies", "hypothesis": True} for field in signals}
    return result


def _events(q, code: str, dependencies) -> dict:
    rows = fetch_bounded_rows(q, "anns_d", days=180, cap=2000, ts_code=code,
                         fields="ts_code,ann_date,rec_time,name,title,url")
    rows = _visible(rows, q, date_fields=("ann_date", "rec_time"), days=180)
    rows = [row for row in rows if _matches_stock(row, code) and row.get("title")]
    notices = [_snippet(row, source="tushare.anns_d") for row in rows]
    names = [str(row.get("name") or "") for row in rows[:5]]
    names.append(extract_text_context(dependencies).get("name", ""))
    news = _news(q, code, names)
    if not notices and not news:
        return {}
    data = {}
    if notices:
        data.update(recent_notices=notices[:20], disclosures_count=len(notices))
    if news:
        data.update(recent_news=news[:10], news_count=len(news), recent_news_label=f"{len(news)} 条已取得新闻")
    unique = {(row["date"], row["title"]): row for row in notices + news}
    timeline = sorted(unique.values(), key=lambda row: row["date"], reverse=True)
    data["event_timeline"] = [f"{row['date'][:10]} · {row['title']}" for row in timeline[:30]]
    data["event_evidence_scope"] = "180-day announcements and 7-day CLS news; observed records, not a complete event universe"
    from ..tushare.native_rules import native_event_signals
    signals = native_event_signals(notices)
    data.update(signals)
    if notices:
        truncated = any(
            err.get("api") == "anns_d" for err in (getattr(q, "errors", None) or [])
        )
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
        data["_field_provenance"] = {field: {"origin": "derived", "source_interface": "anns_d",
            "source_fields": ["title", "ann_date", "rec_time"], "method": "pinned UZI disclosure-title keyword heuristic; first 20 observed notices",
            "hypothesis": True, "absence_scope": "no matching title in observed sample, not proof of no company risk"} for field in signals}
    return data


def collect_macro_evidence(q, dependencies=None):
    """Use dated text for native macro heuristics, independently of rates."""
    from ..tushare.native_rules import (
        MACRO_GROWTH_TERMS,
        macro_growth_provenance,
        macro_growth_snippets,
        native_macro_signals,
    )

    industry = extract_text_context(dependencies).get("industry", "")
    snippets = {}
    for api, date_field, fields in (("monetary_policy", "pub_date", "pub_date,title,url,pdf_url,content_html"),
                                    ("npr", "pubtime", "pubtime,title,url,content_html,pcode,puborg,ptype")):
        rows = fetch_bounded_rows(q, api, days=365, cap=1000 if api == "monetary_policy" else 500,
                             timed=api == "npr", fields=fields)
        rows = _visible(rows, q, date_fields=(date_field,), days=365)
        for row in rows:
            body = _plain(row.get("content_html"))
            if not body.strip():
                continue
            item = _snippet(row, source=f"tushare.{api}", body=body[:12000])
            text = str(row.get("title") or "") + " " + body
            # Topic gates select evidence; reuse the original keyword rule
            # for native fields and the host's growth_momentum extension.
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
            for topic in topics:
                snippets.setdefault(topic, []).append(item)
    if not snippets:
        return {}
    for key, values in snippets.items():
        unique = {(row["date"], row["title"], row["url"]): row for row in values}
        snippets[key] = sorted(unique.values(), key=lambda row: row["date"], reverse=True)[:4]
    if "growth_momentum" in snippets:
        snippets["growth_momentum"] = macro_growth_snippets(snippets["growth_momentum"])
    signals = native_macro_signals(snippets, industry, q.target)
    provenance = {field: {"origin": "derived", "source_interface": "monetary_policy+npr",
        "source_fields": ["content_html", "pub_date", "pubtime", "url"],
        "method": "pinned UZI fetch_macro.main with nonempty dated bodies and native trusted domains",
        "hypothesis": True} for field in signals}
    if "growth_momentum" in signals:
        provenance["growth_momentum"] = {**macro_growth_provenance(source_interface="monetary_policy+npr"),
            "document_fields": ["content_html", "pub_date", "pubtime", "url"]}
    return {**signals, "web_search_snippets": snippets,
        "macro_text_basis": "dated TuShare documents; pinned native textual heuristic, not inferred from market prices",
        "_field_provenance": provenance}


def _sentiment(q, code: str, dependencies) -> dict:
    context = extract_text_context(dependencies)
    data: dict[str, Any] = {}
    provenance: dict[str, Any] = {}
    qa_snippets: list[dict[str, Any]] = []
    qa_api: str | None = None
    suffix = code.upper().rsplit(".", 1)[-1]
    if suffix in {"SH", "SZ"}:
        qa_api = "irm_qa_sh" if suffix == "SH" else "irm_qa_sz"
        rows = fetch_bounded_rows(q, qa_api, days=90, cap=3000, ts_code=code,
                             fields="ts_code,name,trade_date,q,a,pub_time")
        # Require an actual answer publication timestamp, not only question day.
        rows = _visible([row for row in rows if row.get("pub_time")], q,
                        date_fields=("trade_date", "pub_time"), days=90)
        rows = [row for row in rows if _matches_stock(row, code) and (row.get("q") or row.get("a"))]
        if rows:
            qa_snippets = [_snippet(row, source=f"tushare.{qa_api}", title=str(row.get("q") or "")[:300],
                                    body=str(row.get("a") or "")[:2000]) for row in rows[:30]]
            data["exchange_qa_snippets"] = {qa_api: qa_snippets}

    # Query Eastmoney (dc_hot) and THS (ths_hot) historical hot-rank records.
    # Both APIs return historical snapshots for a given ts_code; filter strictly
    # by <= q.target (and explicit cutoff_at) so historical PIT never leaks.
    def _filter_hot(raw_rows: list[dict], *, days: int) -> list[dict]:
        visible = _visible(raw_rows, q, date_fields=("trade_date",), days=days)
        visible = [row for row in visible if _matches_stock(row, code)]
        out = []
        for row in visible:
            stamp = str(row.get("rank_time") or "")
            if stamp:
                published = _timestamp(stamp if len(stamp) > 8 else f"{q.target.isoformat()} {stamp}")
                if published is None or published.date() > q.target:
                    continue
            out.append({key: value for key, value in row.items() if not key.startswith("_")})
        return out

    dc_raw = q.rows("dc_hot", optional=True, ts_code=code, market="A股市场", hot_type="人气榜")
    if len(dc_raw) >= 2000:
        _error(q, "dc_hot", "ResponseTruncated")
    dc_30d = _filter_hot(dc_raw, days=30)
    dc_180d = _filter_hot(dc_raw, days=180)

    ths_raw = q.rows("ths_hot", optional=True, ts_code=code, market="热股")
    if len(ths_raw) >= 2000:
        _error(q, "ths_hot", "ResponseTruncated")
    ths_30d = _filter_hot(ths_raw, days=30)
    ths_180d = _filter_hot(ths_raw, days=180)

    if dc_30d or ths_30d or dc_180d or ths_180d:
        data["stock_popularity"] = {
            "eastmoney_30d": dc_30d,
            "ths_30d": ths_30d,
            "eastmoney_latest_180d": dc_180d[:5],
            "ths_latest_180d": ths_180d[:5],
            "eastmoney": dc_30d or dc_180d[:5],
            "scope": "backtestable Eastmoney (dc_hot) + THS (ths_hot) Top-100 hot-rank snapshots",
        }
        data["stock_popularity_count"] = len(dc_30d) + len(ths_30d)

    news = _news(q, code, [context.get("name", "")])
    if news:
        data["news_multi_source"] = {"sources": {"tushare_cls": news[:30]}, "sources_ok": 1, "total_hits": len(news)}
        data["news_sources_ok"], data["news_total_hits"] = 1, len(news)

    # Extract standardized A-share backtestable sentiment & heat metrics
    # whenever at least one of dc_hot / ths_hot / irm_qa / news succeeded.
    has_any_source = bool(qa_snippets or dc_180d or ths_180d or news)
    if not has_any_source:
        return data

    dc_days_30d = len({str(r.get("trade_date") or "")[:8] for r in dc_30d})
    ths_days_30d = len({str(r.get("trade_date") or "")[:8] for r in ths_30d})
    all_ranks_30d = []
    for r in dc_30d + ths_30d:
        try:
            rank_val = int(float(r.get("rank")))
            if rank_val > 0:
                all_ranks_30d.append(rank_val)
        except (TypeError, ValueError):
            pass
    best_rank_30d = min(all_ranks_30d) if all_ranks_30d else None

    concepts: list[str] = []
    for r in ths_180d[:10]:
        raw_concept = r.get("concept")
        if isinstance(raw_concept, str) and raw_concept.strip().startswith("["):
            try:
                parsed_c = json.loads(raw_concept)
                if isinstance(parsed_c, list):
                    for item in parsed_c:
                        s = str(item).strip()
                        if s and s not in concepts:
                            concepts.append(s)
            except ValueError:
                pass

    # Keyword polarity across dated Q&A answers + CLS news (strictly PIT).
    pos_kws = ("看好", "强势", "上涨", "涨停", "突破", "利好", "龙头", "加仓", "买入",
               "增长", "领先", "订单", "景气", "量产", "积极", "提升", "稳步", "强劲", "优势", "扩大", "高景气")
    neg_kws = ("看空", "下跌", "亏损", "利空", "减仓", "卖出", "割肉", "杀跌",
               "下滑", "承压", "放缓", "诉讼", "违规", "处罚", "退市", "减值", "恶化")
    corpus_parts = [f"{r.get('title', '')} {r.get('body', '')}" for r in qa_snippets]
    corpus_parts.extend(f"{r.get('title', '')} {r.get('body', '')}" for r in news)
    corpus_text = " ".join(corpus_parts)
    pos_hits = sum(corpus_text.count(kw) for kw in pos_kws) if corpus_text else 0
    neg_hits = sum(corpus_text.count(kw) for kw in neg_kws) if corpus_text else 0
    has_polarity = (pos_hits + neg_hits) > 0
    positive_pct_num = round(pos_hits / (pos_hits + neg_hits) * 100.0, 1) if has_polarity else None

    # Deterministic 0-100 backtestable thermometer:
    # - Hot-rank frequency & best rank (0..60)
    # - Exchange Q&A investor engagement (0..25)
    # - Polarity adjustment (0..15, neutral 7.5 when no polarity text)
    rank_bonus = 15 if (best_rank_30d and best_rank_30d <= 30) else (8 if (best_rank_30d and best_rank_30d <= 60) else 0)
    hot_score = min(60.0, dc_days_30d * 8.0 + ths_days_30d * 8.0 + rank_bonus)
    qa_score = min(25.0, len(qa_snippets) * 1.5)
    pol_score = (positive_pct_num / 100.0 * 15.0) if positive_pct_num is not None else 7.5
    thermometer = int(round(max(0.0, min(100.0, hot_score + qa_score + pol_score))))

    heat_parts = []
    if dc_days_30d or ths_days_30d:
        heat_parts.append(f"近30日东财Top100上榜{dc_days_30d}天、同花顺热股上榜{ths_days_30d}天")
        if best_rank_30d is not None:
            heat_parts.append(f"最高第{best_rank_30d}名")
    else:
        heat_parts.append("近30日未入东财/同花顺Top100")
    if qa_snippets:
        heat_parts.append(f"近90日互动问答{len(qa_snippets)}条")
    heat_label = f"A股标准热度 {thermometer}/100（{'，'.join(heat_parts)}）"

    platform_snippets: dict[str, list[dict[str, Any]]] = {}
    if qa_snippets and qa_api:
        platform_snippets[qa_api] = [
            {"title": r["title"][:120], "body": r["body"][:240], "date": r["date"], "source": r["source"]}
            for r in qa_snippets[:8]
        ]
    if dc_30d or ths_30d:
        platform_snippets["hot_rank_30d"] = [
            {
                "title": f"{'东财人气榜' if r in dc_30d else '同花顺热股'} 第{r.get('rank')}名",
                "body": f"日期 {r.get('trade_date')}，涨跌幅 {r.get('pct_change')}%，现价 {r.get('current_price')}",
                "date": str(r.get("trade_date") or ""),
                "source": "tushare.dc_hot" if r in dc_30d else "tushare.ths_hot",
            }
            for r in (dc_30d[:5] + ths_30d[:5])
        ]
    if news:
        platform_snippets["tushare_cls"] = [
            {"title": r["title"][:120], "body": r["body"][:240], "date": r["date"], "source": r["source"]}
            for r in news[:5]
        ]
    # Ensure non-empty historical reference if only 180d hot ranks exist
    if not platform_snippets and (dc_180d or ths_180d):
        platform_snippets["hot_rank_180d_reference"] = [
            {
                "title": f"历史热榜参考（近30日无上榜，180日内最近上榜第{r.get('rank')}名）",
                "body": f"日期 {r.get('trade_date')}，涨跌幅 {r.get('pct_change')}%",
                "date": str(r.get("trade_date") or ""),
                "source": "tushare.hot_rank",
            }
            for r in (dc_180d[:2] + ths_180d[:2])
        ]

    hot_trend_mentions = {
        "basis": "tushare_dc_hot_and_ths_hot_pit",
        "window_days": 30,
        "eastmoney_top100_days_30d": dc_days_30d,
        "ths_top100_days_30d": ths_days_30d,
        "best_rank_30d": best_rank_30d,
        "total_hits": dc_days_30d + ths_days_30d,
        "latest_dc_hot_date": dc_180d[0].get("trade_date") if dc_180d else None,
        "latest_ths_hot_date": ths_180d[0].get("trade_date") if ths_180d else None,
        "concepts": concepts[:10],
    }

    if has_polarity and positive_pct_num is not None:
        sentiment_label = (
            "乐观（A股互动/资讯口径）" if positive_pct_num > 60
            else "悲观（A股互动/资讯口径）" if positive_pct_num < 40
            else "中性（A股互动/资讯口径）"
        )
        positive_pct_str = f"{positive_pct_num:.1f}%"
    else:
        sentiment_label = "中性（近90日无极性词命中，仅热度观测）"
        positive_pct_str = "证据不足"

    data.update({
        "xueqiu_heat": heat_label,
        "thermometer_value": thermometer,
        "positive_pct": positive_pct_str,
        "sentiment_label": sentiment_label,
        "platform_snippets": platform_snippets,
        "hot_trend_mentions": hot_trend_mentions,
        "sentiment_data_available": has_polarity or bool(dc_30d or ths_30d or qa_snippets),
        "sentiment_basis": {
            "policy": "tushare-standardized-ashare-sentiment-v1",
            "note": "基于 TuShare 东财人气榜(dc_hot)+同花顺热股(ths_hot)+交易所互动问答(irm_qa) 构建的可回测A股标准情绪口径；替代原DDGS/雪球实时拼凑口径",
            "dc_hot_30d_days": dc_days_30d,
            "ths_hot_30d_days": ths_days_30d,
            "irm_qa_90d_count": len(qa_snippets),
            "polarity_pos_hits": pos_hits,
            "polarity_neg_hits": neg_hits,
            "as_of_date": q.target.isoformat(),
        },
    })
    meta = {
        "provider": "tushare_standardized_sentiment",
        "origin": "derived",
        "source_interface": "dc_hot+ths_hot+irm_qa",
        "policy": "tushare-standardized-ashare-sentiment-v1",
    }
    for key in ("xueqiu_heat", "thermometer_value", "positive_pct", "sentiment_label", "platform_snippets", "hot_trend_mentions"):
        provenance[key] = meta
    data["_field_provenance"] = provenance
    return data


def collect_text_dimension(dimension: str, q, code: str, dependencies=None, historical=False) -> dict:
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
