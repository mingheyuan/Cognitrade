"""Project observed TuShare rankings and dated text using the original heat and polarity rules."""

from __future__ import annotations

import json
import math
from dataclasses import dataclass
from datetime import date
from typing import TypedDict

from research_system.adapters.tushare.queries import Rows
from research_system.common.numbers import parse_python_float


class Snippet(TypedDict):
    date: str
    title: str
    body: str
    url: str
    source: str


@dataclass(frozen=True)
class Popularity:
    recent: Rows
    extended: Rows

    @property
    def days(self) -> int:
        return len({str(row.get("trade_date") or "")[:8] for row in self.recent})


def _best_rank(rows: Rows) -> int | None:
    ranks: list[int] = []
    for row in rows:
        number = parse_python_float(row.get("rank"))
        if number is not None and not math.isnan(number):
            rank = int(number)
            if rank > 0:
                ranks.append(rank)
    return min(ranks, default=None)


def _parse_concepts(rows: Rows) -> list[str]:
    concepts: list[str] = []
    for row in rows[:10]:
        raw = row.get("concept")
        if isinstance(raw, str) and raw.strip().startswith("["):
            try:
                parsed = json.loads(raw)
            except ValueError:
                # A malformed provider list gives no evidence about that day's concepts.
                parsed = None
            if isinstance(parsed, list):
                for item in parsed:
                    name = str(item).strip()
                    if name and name not in concepts:
                        concepts.append(name)
    return concepts[:10]


def _count_keywords(items: list[Snippet]) -> tuple[int, int]:
    pos_kws = (
        "看好",
        "强势",
        "上涨",
        "涨停",
        "突破",
        "利好",
        "龙头",
        "加仓",
        "买入",
        "增长",
        "领先",
        "订单",
        "景气",
        "量产",
        "积极",
        "提升",
        "稳步",
        "强劲",
        "优势",
        "扩大",
        "高景气",
    )
    neg_kws = (
        "看空",
        "下跌",
        "亏损",
        "利空",
        "减仓",
        "卖出",
        "割肉",
        "杀跌",
        "下滑",
        "承压",
        "放缓",
        "诉讼",
        "违规",
        "处罚",
        "退市",
        "减值",
        "恶化",
    )
    text = " ".join(f"{row['title']} {row['body']}" for row in items)
    return sum(text.count(word) for word in pos_kws), sum(text.count(word) for word in neg_kws)


def _heat_score(
    dc_days_30d: int,
    ths_days_30d: int,
    best_rank_30d: int | None,
    qa_count: int,
    positive_pct_num: float | None,
) -> tuple[int, str]:
    # Deterministic 0-100 backtestable thermometer:
    # - Hot-rank frequency & best rank (0..60)
    # - Exchange Q&A investor engagement (0..25)
    # - Polarity adjustment (0..15, neutral 7.5 when no polarity text)
    rank_bonus = (
        15
        if (best_rank_30d and best_rank_30d <= 30)
        else (8 if (best_rank_30d and best_rank_30d <= 60) else 0)
    )
    hot_score = min(60.0, dc_days_30d * 8.0 + ths_days_30d * 8.0 + rank_bonus)
    qa_score = min(25.0, qa_count * 1.5)
    pol_score = (positive_pct_num / 100.0 * 15.0) if positive_pct_num is not None else 7.5
    thermometer = round(max(0.0, min(100.0, hot_score + qa_score + pol_score)))

    heat_parts = []
    if dc_days_30d or ths_days_30d:
        heat_parts.append(f"近30日东财Top100上榜{dc_days_30d}天、同花顺热股上榜{ths_days_30d}天")
        if best_rank_30d is not None:
            heat_parts.append(f"最高第{best_rank_30d}名")
    else:
        heat_parts.append("近30日未入东财/同花顺Top100")
    if qa_count:
        heat_parts.append(f"近90日互动问答{qa_count}条")
    heat_label = f"A股标准热度 {thermometer}/100（{'，'.join(heat_parts)}）"

    return thermometer, heat_label


def _platform_samples(
    qa_api: str | None, qa_snippets: list[Snippet], news: list[Snippet], dc: Popularity, ths: Popularity
) -> dict[str, Rows]:
    dc_30d, ths_30d = dc.recent, ths.recent
    dc_180d, ths_180d = dc.extended, ths.extended
    platform_snippets: dict[str, Rows] = {}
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

    return platform_snippets


def _mentions(
    dc: Popularity, ths: Popularity, dc_days_30d: int, ths_days_30d: int, best_rank_30d: int | None
) -> dict[str, object]:
    dc_180d, ths_180d = dc.extended, ths.extended
    return {
        "basis": "tushare_dc_hot_and_ths_hot_pit",
        "window_days": 30,
        "eastmoney_top100_days_30d": dc_days_30d,
        "ths_top100_days_30d": ths_days_30d,
        "best_rank_30d": best_rank_30d,
        "total_hits": dc_days_30d + ths_days_30d,
        "latest_dc_hot_date": dc_180d[0].get("trade_date") if dc_180d else None,
        "latest_ths_hot_date": ths_180d[0].get("trade_date") if ths_180d else None,
        "concepts": _parse_concepts(ths_180d),
    }


def _labels(positive_pct_num: float | None) -> tuple[str, str]:
    if positive_pct_num is not None:
        sentiment_label = (
            "乐观（A股互动/资讯口径）"
            if positive_pct_num > 60
            else "悲观（A股互动/资讯口径）"
            if positive_pct_num < 40
            else "中性（A股互动/资讯口径）"
        )
        positive_pct_str = f"{positive_pct_num:.1f}%"
    else:
        sentiment_label = "中性（近90日无极性词命中，仅热度观测）"
        positive_pct_str = "证据不足"

    return sentiment_label, positive_pct_str


def project_sentiment(
    target: date,
    qa_api: str | None,
    qa_snippets: list[Snippet],
    dc: Popularity,
    ths: Popularity,
    news: list[Snippet],
) -> dict[str, object]:
    data: dict[str, object] = {}
    if qa_snippets:
        data["exchange_qa_snippets"] = {qa_api: qa_snippets}
    dc_30d, ths_30d = dc.recent, ths.recent
    dc_180d, ths_180d = dc.extended, ths.extended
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

    if news:
        data["news_multi_source"] = {
            "sources": {"tushare_cls": news[:30]},
            "sources_ok": 1,
            "total_hits": len(news),
        }
        data["news_sources_ok"], data["news_total_hits"] = 1, len(news)

    # Extract standardized A-share backtestable sentiment & heat metrics
    # whenever at least one of dc_hot / ths_hot / irm_qa / news succeeded.
    has_any_source = bool(qa_snippets or dc_180d or ths_180d or news)
    if not has_any_source:
        return data

    dc_days_30d, ths_days_30d = dc.days, ths.days
    best_rank_30d = _best_rank(dc_30d + ths_30d)
    hot_trend_mentions = _mentions(dc, ths, dc_days_30d, ths_days_30d, best_rank_30d)
    pos_hits, neg_hits = _count_keywords(qa_snippets + news)
    has_polarity = (pos_hits + neg_hits) > 0
    positive_pct_num = round(pos_hits / (pos_hits + neg_hits) * 100.0, 1) if has_polarity else None

    thermometer, heat_label = _heat_score(
        dc_days_30d, ths_days_30d, best_rank_30d, len(qa_snippets), positive_pct_num
    )
    platform_snippets = _platform_samples(qa_api, qa_snippets, news, dc, ths)
    sentiment_label, positive_pct_str = _labels(positive_pct_num)
    data.update(
        {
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
                "as_of_date": target.isoformat(),
            },
        }
    )
    data["_field_provenance"] = _sentiment_sources()
    return data


def _sentiment_sources() -> dict[str, dict[str, str]]:
    meta = {
        "provider": "tushare_standardized_sentiment",
        "origin": "derived",
        "source_interface": "dc_hot+ths_hot+irm_qa",
        "policy": "tushare-standardized-ashare-sentiment-v1",
    }
    return dict.fromkeys(
        (
            "xueqiu_heat",
            "thermometer_value",
            "positive_pct",
            "sentiment_label",
            "platform_snippets",
            "hot_trend_mentions",
        ),
        meta,
    )
