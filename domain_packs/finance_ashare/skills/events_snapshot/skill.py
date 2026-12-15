from __future__ import annotations

from datetime import date, datetime
from typing import Any

from domain_packs.finance_ashare.skills.text_snapshot import (
    NativeTextSnapshot,
    TextRequest,
)
from research_system.adapters.vendors.akshare_events_adapter import AkShareEventsAdapter
from research_system.adapters.vendors.market_router import MarketRouter
from research_system.adapters.vendors.provider_registry import VendorProviderRegistry
from research_system.adapters.vendors.uzi_news_adapter import UziNewsAdapter
from research_system.adapters.vendors.uzi_web_search_adapter import UziWebSearchAdapter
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
        request = TextRequest(
            "events", self.skill_name, query, symbol, as_of_date, cutoff_at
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
        self._collect_disclosures(result, symbol)
        result.add_news(
            lambda: UziNewsAdapter().get_news(symbol=symbol, name=query, limit=20)
        )
        result.add_search(
            "web_events",
            lambda: UziWebSearchAdapter().search(
                query=f"{query} 最新动态 公告 合同 订单 业绩",
                dimension="events",
                max_results=8,
            ),
        )
        available = result.facts.get("observation_status") == "verified_empty" or any(
            bool(value)
            for key, value in result.facts.items()
            if key not in {"symbol", "source_id"}
        )
        return result.finish(
            available=available,
            high_confidence=bool(result.facts.get("event_notices")),
            theme=None,
        )

    def _collect_disclosures(self, result: NativeTextSnapshot, symbol: str) -> None:
        facts, trace, field_sources = result.facts, result.trace, result.field_sources
        try:
            cninfo_facts = self.adapter.get_events_snapshot(
                symbol=symbol, as_of_date=result.as_of_date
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
        except (
            OSError,
            ValueError,
            TypeError,
            LookupError,
            RuntimeError,
        ) as exc:  # A source failure does not establish a verified empty event list.
            record_runtime_failure("events.cninfo", exc)
            trace.append(
                {
                    "provider_id": "cninfo_events",
                    "source_id": "cninfo",
                    "status": "provider_unavailable",
                    "error_type": exc.__class__.__name__,
                }
            )
