from __future__ import annotations

from collections.abc import Mapping
from datetime import date, datetime
from typing import Any

from domain_packs.finance_ashare.skills.text_snapshot import (
    NativeTextSnapshot,
    TextRequest,
)
from research_system.adapters.vendors.akshare_sentiment_adapter import (
    AkShareSentimentAdapter,
)
from research_system.adapters.vendors.market_router import MarketRouter
from research_system.adapters.vendors.provider_registry import VendorProviderRegistry
from research_system.adapters.vendors.uzi_hottrend_adapter import UziHotTrendAdapter
from research_system.adapters.vendors.uzi_news_adapter import UziNewsAdapter
from research_system.adapters.vendors.uzi_web_search_adapter import UziWebSearchAdapter
from research_system.runtime.event_store import record_runtime_failure


class SentimentSnapshotSkill:
    skill_name = "sentiment_snapshot_skill"

    def __init__(
        self,
        provider_registry: VendorProviderRegistry | None = None,
        market_router: MarketRouter | None = None,
    ) -> None:
        self.provider_registry = provider_registry
        self.market_router = market_router or MarketRouter()
        self.adapter = AkShareSentimentAdapter()

    def run(
        self,
        *,
        query: str,
        symbol: str | None = None,
        as_of_date: date | None = None,
        cutoff_at: datetime | None = None,
        dependencies: dict[str, dict[str, Any]] | None = None,
    ) -> dict[str, Any]:
        request = TextRequest(
            "sentiment", self.skill_name, query, symbol, as_of_date, cutoff_at
        )
        return request.collect(
            self.provider_registry, dependencies, lambda _: self._run_native(request)
        )

    def _run_native(
        self,
        request: TextRequest,
    ) -> dict[str, object]:
        symbol, query, as_of_date = request.symbol, request.query, request.as_of_date
        result = NativeTextSnapshot(
            request.kind, request.skill, query, symbol, as_of_date
        )
        configured = result.configured_sources(self.provider_registry)
        if not symbol:
            return result.missing_scope(self.adapter.vendor_name, configured)
        self._collect_sentiment(result, symbol)
        result.add_search(
            "platform_snippets",
            lambda: UziWebSearchAdapter().search(
                query=f"{query} 股票 舆情 雪球 股吧 大V",
                dimension="sentiment",
                max_results=10,
            ),
        )
        self._collect_trends(result, symbol)
        result.add_news(
            lambda: UziNewsAdapter().get_news(symbol=symbol, name=query, limit=15)
        )
        return result.finish(
            available=_parse_sentiment_availability(result.facts),
            high_confidence=False,
            theme=None,
        )

    def _collect_sentiment(self, result: NativeTextSnapshot, symbol: str) -> None:
        facts, trace = result.facts, result.trace
        try:
            facts.update(
                self.adapter.get_sentiment_snapshot(
                    symbol=symbol, as_of_date=result.as_of_date
                )
            )
            trace.append(
                {
                    "provider_id": "akshare_sentiment",
                    "source_id": "em_data",
                    "status": "available",
                }
            )
        except (
            OSError,
            ValueError,
            TypeError,
            LookupError,
            RuntimeError,
        ) as exc:  # Keep the observation separate from current-only sentiment sources.
            record_runtime_failure("sentiment.akshare", exc)
            trace.append(
                {
                    "provider_id": "akshare_sentiment",
                    "source_id": "em_data",
                    "status": "provider_unavailable",
                    "error_type": exc.__class__.__name__,
                }
            )

    @staticmethod
    def _collect_trends(result: NativeTextSnapshot, symbol: str) -> None:
        if result.as_of_date is not None:
            result.trace.append(
                {
                    "provider_id": "hottrend_sentiment",
                    "source_id": "hottrend",
                    "status": "not_queried",
                    "reason_code": "current_only",
                    "error_type": None,
                }
            )
            return
        try:
            hot = UziHotTrendAdapter().get_mentions(
                name=result.query, extra_keywords=[symbol]
            )
            result.facts["hot_trend_mentions"] = hot
            if sources := hot.get("source_trace"):
                result.trace.extend(list(sources))
        except (OSError, ValueError, TypeError, LookupError, RuntimeError) as exc:
            record_runtime_failure("sentiment.hottrend", exc)
            result.trace.append(
                {
                    "provider_id": "hottrend_sentiment",
                    "source_id": "hottrend",
                    "status": "provider_unavailable",
                    "reason_code": None,
                    "error_type": type(exc).__name__,
                }
            )


def _parse_sentiment_availability(facts: Mapping[str, Any]) -> bool:
    return bool(
        facts.get("hot_rank_latest")
        or facts.get("hot_rank_detail")
        or facts.get("hot_keywords")
        or facts.get("news_samples")
        or facts.get("platform_snippets")
        or (facts.get("hot_trend_mentions") or {}).get("total_hits")
        or any((facts.get("news_multi_source") or {}).values())
    )
