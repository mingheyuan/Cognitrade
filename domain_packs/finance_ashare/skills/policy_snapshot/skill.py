from __future__ import annotations

import re
from datetime import date, datetime
from typing import Any

from research_system.adapters.vendors.akshare_catalyst_adapter import (
    describe_disclosure_error,
)
from research_system.adapters.vendors.akshare_policy_adapter import AkSharePolicyAdapter
from research_system.adapters.vendors.provider_execution import failure_facts
from research_system.adapters.vendors.provider_registry import VendorProviderRegistry
from research_system.adapters.vendors.uzi_news_adapter import UziNewsAdapter
from research_system.adapters.vendors.uzi_web_search_adapter import UziWebSearchAdapter
from research_system.runtime.event_store import record_runtime_failure
from research_system.schemas.snapshots import SnapshotSource, VerifiedSnapshot


class PolicySnapshotSkill:
    skill_name = "policy_snapshot_skill"

    def __init__(self, provider_registry: VendorProviderRegistry | None = None) -> None:
        self.provider_registry = provider_registry
        self.adapter = AkSharePolicyAdapter()

    def run(
        self,
        *,
        query: str,
        sector: str | None = None,
        constituents: list[dict[str, Any]] | None = None,
        symbol: str | None = None,
        as_of_date: date | None = None,
        cutoff_at: datetime | None = None,
        dependencies: dict[str, dict[str, Any]] | None = None,
    ) -> dict[str, Any]:
        """Route source acquisition before the existing bounded fallback."""
        from domain_packs.finance_ashare.vendor.uzi_3_9_2.source_priority import run_preferred_dimension

        arguments = dict(query=query, symbol=symbol, as_of_date=as_of_date, cutoff_at=cutoff_at, dependencies=dependencies, sector=sector, constituents=constituents)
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
            "13_policy", symbol, fallback, as_of_date=as_of_date,
            settings=self.provider_registry.settings if self.provider_registry else None,
            dependencies=preferred_dependencies,
        )
        source_meta = result.get("_source") or {}
        if source_meta.get("source_id") not in {"tushare_proxy", "tushare"}:
            return {**original, "source_trace": list(result.get("_source_trace") or [])}
        source = SnapshotSource(
            skill=self.skill_name, vendor=source_meta.get("vendor") or source_meta["source_id"],
            provider_id=source_meta["provider_id"], source_id=source_meta["source_id"],
            chain_position=0, dim="policy",
        )
        partial = (result.get("_pipeline") or {}).get("quality") == "partial"
        return VerifiedSnapshot(
            snapshot_type="policy", symbol=symbol, query=query,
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
        sector: str | None = None,
        constituents: list[dict[str, Any]] | None = None,
        symbol: str | None = None,
        as_of_date: date | None = None,
        cutoff_at: datetime | None = None,
        dependencies: dict[str, dict[str, Any]] | None = None,
    ) -> dict[str, Any]:
        snapshot_date = (as_of_date or date.today()).isoformat()
        theme = str(
            sector or " ".join(item for item in (symbol, query) if item) or ""
        ).strip()
        if as_of_date is not None:
            basic = (dependencies or {}).get("0_basic") or {}
            from research_system.market_data.fixed_pit_inputs import (
                fixed_historical_profile,
            )
            fixed = fixed_historical_profile(dependencies, symbol=symbol, day=as_of_date, cutoff=cutoff_at)
            if fixed is not None:
                basic = fixed
            proof = basic.get("_pit_context") or {}
            proved = proof.get("safe") is True and proof.get("requested_as_of_date") == as_of_date.isoformat()
            data = (basic.get("data") or {}) if proved else {}
            # Unknown historical industry stays unknown. The known requested
            # stock code is still sufficient for a bounded disclosure query.
            theme = str(sector or data.get("industry") or "").strip()
            code = str(symbol or "").split(".")[0]
            constituents = [{"code": code, "name": str(data.get("name") or "")}] if re.fullmatch(r"\d{6}", code) else []
        provider_chain = (
            self.provider_registry.get_provider_chain("policy", "cn_sector")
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
                "provider_id": "akshare_policy",
                "source_id": "akshare",
                "status": "configured",
            }
        ]
        if not theme and not (as_of_date is not None and constituents):
            primary_source = SnapshotSource(
                skill=self.skill_name,
                vendor=self.adapter.vendor_name,
                from_cache=False,
                provider_id="akshare_policy",
                source_id="akshare",
                chain_position=0,
                dim="policy",
            )
            return VerifiedSnapshot(
                snapshot_type="policy",
                symbol=symbol,
                query=query,
                snapshot_date=snapshot_date,
                facts={**failure_facts("no_data"), "missing_scope": "sector"},
                source=primary_source,
                primary_source=primary_source,
                missing_fields=["sector"],
                source_trace=provider_trace,
                degraded=True,
                degrade_reason="sector_missing",
            ).model_dump(mode="json")
        facts: dict[str, Any] = {}
        trace: list[dict[str, Any]] = []
        field_sources = {}
        policy_search = None
        if as_of_date is not None and theme:
            # Keep the four native topics after both TuShare endpoints. Do this
            # before ancillary company notices can consume the search budget.
            from research_system.adapters.vendors.uzi_policy_search import collect_policy_search
            from research_system.runtime.platform.settings import Settings
            settings = self.provider_registry.settings if self.provider_registry else Settings.from_env()
            try:
                policy_search = collect_policy_search(industry=theme, as_of_date=as_of_date,
                    cutoff_at=cutoff_at, workspace_root=settings.workspace_root)
                facts.update(policy_search.get("data") or {})
                trace.extend(policy_search.get("_source_trace") or [])
                field_sources.update(policy_search.get("field_sources") or {})
            except (OSError, ValueError, TypeError, LookupError, RuntimeError) as exc:  # Historical search failures must retain the frozen source scope.
                record_runtime_failure("policy.history", exc)
                trace.append({"provider_id": "ddgs_policy", "source_id": "ddgs",
                              "status": "provider_unavailable", "error_type": type(exc).__name__})
        try:
            facts.update(
                self.adapter.get_policy_snapshot(
                    theme=theme,
                    constituents=constituents,
                    as_of_date=as_of_date,
                )
            )
            trace.append(
                {
                    "provider_id": "akshare_policy",
                    "source_id": "em_data",
                    "status": "no_data" if facts.get("policy_query_status") == "empty" else "provider_unavailable" if facts.get("policy_query_status") == "failed" else "available",
                    **({"query_window": facts["query_window"]} if facts.get("query_window") else {}),
                }
            )
            trace.extend({"provider_id": "akshare_policy", **row} for row in facts.get("provider_attempts") or [])
        except (OSError, ValueError, TypeError, LookupError, RuntimeError) as exc:  # A failed policy response cannot erase independent search results.
            record_runtime_failure("policy.akshare", exc)
            trace.append(
                {
                    "provider_id": "akshare_policy",
                    "source_id": "em_data",
                    "status": "provider_unavailable",
                    **describe_disclosure_error(exc),
                }
            )
        try:
            if as_of_date is not None:
                # Bounded topic search above owns historical material. The
                # generic "latest policy" query is only a current-sector path.
                web = None
            else:
                web = UziWebSearchAdapter().search(
                    query=f"{theme} 最新政策 监管 原文", dimension="policy", max_results=10
                )
            if web is not None:
                facts["official_policy_search"] = web.get("results") or []
                trace.extend(web.get("source_trace") or [{
                    "provider_id": "ddgs_policy", "source_id": "ddgs",
                    "status": "available", "count": web.get("result_count", 0),
                }])
        except Exception as exc:  # noqa: BLE001 - Third-party web search is independent of the policy source.
            record_runtime_failure("policy.search", exc)
            trace.append(
                {
                    "provider_id": "ddgs_policy",
                    "source_id": "ddgs",
                    "status": "provider_unavailable",
                    "error_type": exc.__class__.__name__,
                }
            )
        if as_of_date is not None:
            trace.append({
                "provider_id": "uzi_news_policy",
                "source_id": "uzi_news_http",
                "status": "not_queried",
                "reason_code": "unbounded_news",
                "error_type": None,
            })
        else:
            try:
                news = UziNewsAdapter().get_news(name=theme, limit=20)
                facts["news_multi_source"] = news.get("sources") or {}
                trace.extend(list(news.get("source_trace") or []))
            except (OSError, ValueError, TypeError, LookupError, RuntimeError) as exc:  # Keep the separate source trace when current data is unavailable.
                record_runtime_failure("policy.news", exc)
                trace.append({
                    "provider_id": "uzi_news_policy",
                    "source_id": "uzi_news_http",
                    "status": "provider_unavailable",
                    "reason_code": None,
                    "error_type": exc.__class__.__name__,
                })
        if policy_search is not None:
            facts["query_window"] = policy_search["data"]["query_window"]
        search_available = any(facts.get("snippets", {}).values())
        available = (bool(search_available or facts.get("policy_signals") or facts.get("regulatory_signals"))
                     if as_of_date is not None else any(bool(value) for value in facts.values()))
        if search_available:
            facts["policy_query_status"] = "available"
        primary_source = SnapshotSource(
            skill=self.skill_name,
            vendor="uzi_policy",
            from_cache=False,
            provider_id="uzi_policy_multi",
            source_id=next(
                (
                    str(row.get("source_id"))
                    for row in trace
                    if row.get("status") == "available"
                ),
                "ddgs",
            ),
            chain_position=0,
            dim="policy",
        )
        return VerifiedSnapshot(
            snapshot_type="policy",
            symbol=symbol,
            query=query,
            snapshot_date=snapshot_date,
            sector=theme,
            theme=theme,
            facts={
                **facts,
                "availability": "available" if available else "data_gap",
                "data_gap": [] if available else ["policy_sources_empty"],
            },
            source=primary_source,
            primary_source=primary_source,
            source_confidence="high"
            if facts.get("official_policy_search")
            else "medium"
            if available
            else "low",
            source_trace=trace,
            field_sources=field_sources,
            degraded=not available,
            degrade_reason=None if available else "no_data",
        ).model_dump(mode="json")
