from __future__ import annotations

from datetime import date, datetime
from typing import Any

from research_system.adapters.vendors.akshare_events_adapter import AkShareEventsAdapter
from research_system.adapters.vendors.market_router import MarketRouter
from research_system.adapters.vendors.provider_registry import VendorProviderRegistry
from research_system.adapters.vendors.provider_execution import failure_facts
from research_system.adapters.vendors.uzi_news_adapter import UziNewsAdapter
from research_system.adapters.vendors.uzi_web_search_adapter import UziWebSearchAdapter
from research_system.schemas.snapshots import SnapshotSource, VerifiedSnapshot
from research_system.runtime.event_store import record_runtime_failure


class EventsSnapshotSkill:
    skill_name = "events_snapshot_skill"

    def __init__(
        self,
        provider_registry: VendorProviderRegistry | None = None,
        market_router: MarketRouter | None = None,
    ) -> None:
        self.provider_registry = provider_registry
        self.market_router = market_router or MarketRouter()
        self.adapter = AkShareEventsAdapter()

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
            "15_events", symbol, fallback, as_of_date=as_of_date,
            settings=self.provider_registry.settings if self.provider_registry else None,
            dependencies=preferred_dependencies,
        )
        source_meta = result.get("_source") or {}
        if source_meta.get("source_id") not in {"tushare_proxy", "tushare"}:
            return {**original, "source_trace": list(result.get("_source_trace") or [])}
        source = SnapshotSource(
            skill=self.skill_name, vendor=source_meta.get("vendor") or source_meta["source_id"],
            provider_id=source_meta["provider_id"], source_id=source_meta["source_id"],
            chain_position=0, dim="events",
        )
        partial = (result.get("_pipeline") or {}).get("quality") == "partial"
        return VerifiedSnapshot(
            snapshot_type="events", symbol=symbol, query=query,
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
            self.provider_registry.get_provider_chain("events", "cn_equity")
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
                "provider_id": "akshare_events",
                "source_id": "cninfo_events",
                "status": "configured",
            }
        ]
        if not symbol:
            primary_source = SnapshotSource(
                skill=self.skill_name,
                vendor=self.adapter.vendor_name,
                from_cache=False,
                provider_id="akshare_events",
                source_id="akshare",
                chain_position=0,
                dim="events",
            )
            return VerifiedSnapshot(
                snapshot_type="events",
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
        field_sources: dict[str, Any] = {}
        try:
            cninfo_facts = self.adapter.get_events_snapshot(
                symbol=symbol, as_of_date=as_of_date
            )
            facts.update(cninfo_facts)
            for key in (
                "recent_notices",
                "disclosures_count",
                "event_timeline",
                "events_query_coverage",
            ):
                if key in cninfo_facts:
                    field_sources[key] = "cninfo_events"
            for key in ("catalyst", "warnings"):
                if key in cninfo_facts:
                    field_sources[key] = {
                        "provider": "cninfo_events",
                        "origin": "derived",
                        "source_interface": "cninfo.hisAnnouncement",
                        "source_fields": ["announcementTitle", "announcementTime"],
                        "method": "pinned UZI disclosure-title keyword heuristic; first 20 observed notices",
                        "hypothesis": True,
                        "absence_scope": "no matching title in top-20 observed disclosures, not proof of no company event/risk",
                    }
            trace.append(
                {
                    "provider_id": "cninfo_events",
                    "source_id": "cninfo",
                    "status": "available",
                }
            )
        except (OSError, ValueError, TypeError, LookupError, RuntimeError) as exc:  # A source failure does not establish a verified empty event list.
            record_runtime_failure("events.cninfo", exc)
            trace.append(
                {
                    "provider_id": "cninfo_events",
                    "source_id": "cninfo",
                    "status": "provider_unavailable",
                    "error_type": exc.__class__.__name__,
                }
            )
        if as_of_date is not None:
            trace.append(
                {
                    "provider_id": "uzi_news_events",
                    "source_id": "uzi_news_http",
                    "status": "not_queried",
                    "reason_code": "current_only",
                }
            )
        else:
            try:
                news = UziNewsAdapter().get_news(symbol=symbol, name=query, limit=20)
                facts["news_multi_source"] = news.get("sources") or {}
                trace.extend(list(news.get("source_trace") or []))
            except (OSError, ValueError, TypeError, LookupError, RuntimeError) as exc:  # Keep the separate source trace when current data is unavailable.
                record_runtime_failure("events.news", exc)
                trace.append(
                    {
                        "provider_id": "uzi_news_events",
                        "source_id": "uzi_news_http",
                        "status": "provider_unavailable",
                        "error_type": exc.__class__.__name__,
                    }
                )
        if as_of_date is not None:
            trace.append(
                {
                    "provider_id": "ddgs_events",
                    "source_id": "ddgs",
                    "status": "not_queried",
                    "reason_code": "unbounded_search",
                }
            )
        else:
            try:
                web = UziWebSearchAdapter().search(
                    query=f"{query} 最新动态 公告 合同 订单 业绩",
                    dimension="events",
                    max_results=8,
                )
                facts["web_events"] = web.get("results") or []
                trace.extend(
                    list(
                        web.get("source_trace")
                        or [
                            {
                                "provider_id": "ddgs_events",
                                "source_id": "ddgs",
                                "status": "available",
                                "count": web.get("result_count", 0),
                            }
                        ]
                    )
                )
            except Exception as exc:  # noqa: BLE001 - Isolate the optional third-party search from the observed data.
                record_runtime_failure("events.search", exc)
                trace.append(
                    {
                        "provider_id": "ddgs_events",
                        "source_id": "ddgs",
                        "status": "provider_unavailable",
                        "error_type": exc.__class__.__name__,
                    }
                )
        available = facts.get("observation_status") == "verified_empty" or any(
            bool(value)
            for key, value in facts.items()
            if key not in {"symbol", "source_id"}
        )
        primary_source = SnapshotSource(
            skill=self.skill_name,
            vendor="uzi_events",
            from_cache=False,
            provider_id="uzi_events_multi",
            source_id=next(
                (
                    str(row.get("source_id"))
                    for row in trace
                    if row.get("status") == "available"
                ),
                "cninfo",
            ),
            chain_position=0,
            dim="events",
        )
        return VerifiedSnapshot(
            snapshot_type="events",
            symbol=symbol,
            query=query,
            snapshot_date=snapshot_date,
            facts={
                **facts,
                "availability": "available" if available else "data_gap",
                "data_gap": [] if available else ["event_sources_empty"],
            },
            source=primary_source,
            primary_source=primary_source,
            source_confidence="high"
            if facts.get("event_notices")
            else "medium"
            if available
            else "low",
            source_trace=trace,
            field_sources=field_sources,
            degraded=not available,
            degrade_reason=None if available else "no_data",
        ).model_dump(mode="json")
