from __future__ import annotations

from datetime import date, datetime
from typing import Any

from research_system.adapters.vendors.akshare_sentiment_adapter import (
    AkShareSentimentAdapter,
)
from research_system.adapters.vendors.market_router import MarketRouter
from research_system.adapters.vendors.provider_registry import VendorProviderRegistry
from research_system.adapters.vendors.provider_execution import failure_facts
from research_system.adapters.vendors.uzi_hottrend_adapter import UziHotTrendAdapter
from research_system.adapters.vendors.uzi_news_adapter import UziNewsAdapter
from research_system.adapters.vendors.uzi_web_search_adapter import UziWebSearchAdapter
from research_system.schemas.snapshots import SnapshotSource, VerifiedSnapshot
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
        """Route source acquisition before the existing bounded fallback."""
        from domain_packs.finance_ashare.vendor.uzi_3_9_2.source_priority import run_preferred_dimension

        arguments = dict(query=query, symbol=symbol, as_of_date=as_of_date, cutoff_at=cutoff_at, dependencies=dependencies)
        if not symbol:
            return self._run_native(**arguments)
        preferred_dependencies = dependencies or {}
        if as_of_date is not None:
            from research_system.market_data.fixed_pit_inputs import fixed_historical_profile

            basic = fixed_historical_profile(
                dependencies, symbol=symbol, day=as_of_date, cutoff=cutoff_at,
            ) or (dependencies or {}).get("0_basic") or {}
            proof = basic.get("_pit_context") or {}
            # Context used to match historical text must itself be historical.
            preferred_dependencies = (
                {"0_basic": basic} if proof.get("safe") is True
                and proof.get("requested_as_of_date") == as_of_date.isoformat() else {}
            )
        if cutoff_at is not None:
            preferred_dependencies = {**preferred_dependencies, "_tushare_cutoff_at": cutoff_at.isoformat()}
        original = {}

        def fallback():
            original.update(self._run_native(**arguments))
            facts = original.get("facts") or {}
            source = original.get("primary_source") or original["source"]
            return {
                "data": {key: value for key, value in facts.items()
                         if not key.startswith("_") and key not in {"availability", "data_gap", "degrade_reason"}},
                "source": source["provider_id"], "_source": source,
                "_source_trace": list(original.get("source_trace") or []),
                "field_sources": dict(original.get("field_sources") or {}),
            }

        result = run_preferred_dimension(
            "17_sentiment", symbol, fallback, as_of_date=as_of_date,
            settings=self.provider_registry.settings if self.provider_registry else None,
            dependencies=preferred_dependencies,
        )
        source_meta = result.get("_source") or {}
        if source_meta.get("source_id") not in {"tushare_proxy", "tushare"}:
            return {**original, "source_trace": list(result.get("_source_trace") or [])}
        source = SnapshotSource(
            skill=self.skill_name, vendor=source_meta.get("vendor") or source_meta["source_id"],
            provider_id=source_meta["provider_id"], source_id=source_meta["source_id"],
            chain_position=0, dim="sentiment",
        )
        partial = (result.get("_pipeline") or {}).get("quality") == "partial"
        return VerifiedSnapshot(
            snapshot_type="sentiment", symbol=symbol, query=query,
            snapshot_date=(as_of_date or date.today()).isoformat(),
            facts={**dict(result.get("data") or {}), "availability": "available", "_uzi_raw_result": result},
            source=source, primary_source=source,
            source_trace=list(result.get("_source_trace") or []),
            field_sources=dict(result.get("field_sources") or {}),
            degraded=partial, degrade_reason="partial_source_coverage" if partial else None,
        ).model_dump(mode="json")

    def _run_native(
        self,
        *,
        query: str,
        symbol: str | None = None,
        as_of_date: date | None = None,
        cutoff_at: datetime | None = None,
        dependencies: dict[str, dict[str, Any]] | None = None,
    ) -> dict[str, Any]:
        snapshot_date = (as_of_date or date.today()).isoformat()
        provider_chain = (
            self.provider_registry.get_provider_chain("sentiment", "cn_equity")
            if self.provider_registry
            else []
        )
        provider_trace = [
            {
                "provider_id": item.provider_id,
                "source_id": item.source_id,
                "status": "configured",
            }
            for item in provider_chain
        ] or [
            {
                "provider_id": "akshare_sentiment",
                "source_id": "akshare",
                "status": "configured",
            }
        ]
        if not symbol:
            primary_source = SnapshotSource(
                skill=self.skill_name,
                vendor=self.adapter.vendor_name,
                from_cache=False,
                provider_id="akshare_sentiment",
                source_id="akshare",
                chain_position=0,
                dim="sentiment",
            )
            return VerifiedSnapshot(
                snapshot_type="sentiment",
                symbol=None,
                query=query,
                snapshot_date=snapshot_date,
                facts={**failure_facts("no_data"), "missing_scope": "symbol"},
                source=primary_source,
                primary_source=primary_source,
                missing_fields=["symbol"],
                source_trace=provider_trace,
                degraded=True,
                degrade_reason="symbol_missing",
            ).model_dump(mode="json")
        facts: dict[str, Any] = {}
        trace: list[dict[str, Any]] = []
        try:
            facts.update(
                self.adapter.get_sentiment_snapshot(
                    symbol=symbol, as_of_date=as_of_date
                )
            )
            trace.append(
                {
                    "provider_id": "akshare_sentiment",
                    "source_id": "em_data",
                    "status": "available",
                }
            )
        except (OSError, ValueError, TypeError, LookupError, RuntimeError) as exc:  # Keep the observation separate from current-only sentiment sources.
            record_runtime_failure("sentiment.akshare", exc)
            trace.append(
                {
                    "provider_id": "akshare_sentiment",
                    "source_id": "em_data",
                    "status": "provider_unavailable",
                    "error_type": exc.__class__.__name__,
                }
            )

        if as_of_date is not None:
            trace.append({
                "provider_id": "ddgs_sentiment",
                "source_id": "ddgs",
                "status": "not_queried",
                "reason_code": "unbounded_search",
                "error_type": None,
            })
        else:
            try:
                web = UziWebSearchAdapter().search(
                    query=f"{query} 股票 舆情 雪球 股吧 大V",
                    dimension="sentiment",
                    max_results=10,
                )
                facts["platform_snippets"] = web.get("results") or []
                trace.extend(
                    list(
                        web.get("source_trace")
                        or [
                            {
                                "provider_id": "ddgs_sentiment",
                                "source_id": "ddgs",
                                "status": "available",
                                "count": web.get("result_count", 0),
                            }
                        ]
                    )
                )
            except Exception as exc:  # noqa: BLE001 - Isolate the optional third-party search from the observed data.
                record_runtime_failure("sentiment.search", exc)
                trace.append({
                    "provider_id": "ddgs_sentiment",
                    "source_id": "ddgs",
                    "status": "provider_unavailable",
                    "reason_code": None,
                    "error_type": exc.__class__.__name__,
                })

        if as_of_date is not None:
            trace.append({
                "provider_id": "hottrend_sentiment",
                "source_id": "hottrend",
                "status": "not_queried",
                "reason_code": "current_only",
                "error_type": None,
            })
        else:
            try:
                hot = UziHotTrendAdapter().get_mentions(name=query, extra_keywords=[symbol])
                facts["hot_trend_mentions"] = hot
                trace.extend(list(hot.get("source_trace") or []))
            except (OSError, ValueError, TypeError, LookupError, RuntimeError) as exc:  # Keep the separate source trace when current data is unavailable.
                record_runtime_failure("sentiment.hottrend", exc)
                trace.append({
                    "provider_id": "hottrend_sentiment",
                    "source_id": "hottrend",
                    "status": "provider_unavailable",
                    "reason_code": None,
                    "error_type": exc.__class__.__name__,
                })

        if as_of_date is not None:
            trace.append({
                "provider_id": "uzi_news_sentiment",
                "source_id": "uzi_news_http",
                "status": "not_queried",
                "reason_code": "unbounded_news",
                "error_type": None,
            })
        else:
            try:
                news = UziNewsAdapter().get_news(symbol=symbol, name=query, limit=15)
                facts["news_multi_source"] = news.get("sources") or {}
                trace.extend(list(news.get("source_trace") or []))
            except (OSError, ValueError, TypeError, LookupError, RuntimeError) as exc:  # Keep the separate source trace when current data is unavailable.
                record_runtime_failure("sentiment.news", exc)
                trace.append({
                    "provider_id": "uzi_news_sentiment",
                    "source_id": "uzi_news_http",
                    "status": "provider_unavailable",
                    "reason_code": None,
                    "error_type": exc.__class__.__name__,
                })

        available = bool(
            facts.get("hot_rank_latest")
            or facts.get("hot_rank_detail")
            or facts.get("hot_keywords")
            or facts.get("news_samples")
            or facts.get("platform_snippets")
            or (facts.get("hot_trend_mentions") or {}).get("total_hits")
            or any((facts.get("news_multi_source") or {}).values())
        )
        primary_source = SnapshotSource(
            skill=self.skill_name,
            vendor="uzi_sentiment",
            from_cache=False,
            provider_id="uzi_sentiment_multi",
            source_id=next(
                (
                    str(row.get("source_id"))
                    for row in trace
                    if row.get("status") == "available"
                ),
                "ddgs",
            ),
            chain_position=0,
            dim="sentiment",
        )
        return VerifiedSnapshot(
            snapshot_type="sentiment",
            symbol=symbol,
            query=query,
            snapshot_date=snapshot_date,
            facts={
                **facts,
                "availability": "available" if available else "data_gap",
                "data_gap": [] if available else ["sentiment_sources_empty"],
            },
            source=primary_source,
            primary_source=primary_source,
            source_confidence="medium" if available else "low",
            source_trace=trace,
            degraded=not available,
            degrade_reason=None if available else "no_data",
        ).model_dump(mode="json")
