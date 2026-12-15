from __future__ import annotations

import re
from collections.abc import Mapping, MutableMapping
from datetime import date, datetime
from typing import Any

from domain_packs.finance_ashare.skills.text_snapshot import NativeTextSnapshot
from research_system.adapters.vendors.akshare_catalyst_adapter import (
    describe_disclosure_error,
)
from research_system.adapters.vendors.akshare_policy_adapter import AkSharePolicyAdapter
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
        from domain_packs.finance_ashare.vendor.uzi_3_9_2.source_priority import (
            run_preferred_dimension,
        )

        arguments = dict(query=query, symbol=symbol, as_of_date=as_of_date, cutoff_at=cutoff_at, dependencies=dependencies, sector=sector, constituents=constituents)
        if not symbol:
            return self._run_native(**arguments)
        preferred_dependencies = dependencies or {}
        if as_of_date is not None:
            from research_system.market_data.fixed_pit_inputs import (
                fixed_historical_profile,
            )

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
        result = NativeTextSnapshot(
            "policy", self.skill_name, query, symbol, as_of_date
        )
        if as_of_date is not None:
            theme, constituents = _parse_historical_scope(
                sector, symbol, as_of_date, cutoff_at, dependencies
            )
        else:
            theme = (
                sector or " ".join(item for item in (symbol, query) if item)
            ).strip()
        configured = result.configured_sources(self.provider_registry)
        if not theme and not (as_of_date is not None and constituents):
            return result.missing_scope(self.adapter.vendor_name, configured)
        policy_search = None
        if as_of_date is not None and theme:
            # Preserve the historical search budget before querying company notices.
            policy_search = self._collect_topics(result, theme, as_of_date, cutoff_at)
        self._collect_policy(result, theme, constituents)
        result.add_search(
            "official_policy_search",
            lambda: UziWebSearchAdapter().search(
                query=f"{theme} 最新政策 监管 原文",
                dimension="policy",
                max_results=10,
            ),
        )
        result.add_news(lambda: UziNewsAdapter().get_news(name=theme, limit=20))
        if policy_search is not None:
            result.facts["query_window"] = policy_search["data"]["query_window"]
        available = _parse_policy_availability(result.facts, as_of_date)
        return result.finish(
            available=available,
            high_confidence=bool(result.facts.get("official_policy_search")),
            theme=theme,
        )

    def _collect_topics(
        self,
        result: NativeTextSnapshot,
        theme: str,
        as_of_date: date,
        cutoff_at: datetime | None,
    ) -> Mapping[str, Any] | None:
        from research_system.adapters.vendors.uzi_policy_search import (
            collect_policy_search,
        )
        from research_system.runtime.platform.settings import Settings

        settings = (
            self.provider_registry.settings
            if self.provider_registry
            else Settings.from_env()
        )
        search: Mapping[str, Any] | None = None
        try:
            search = collect_policy_search(
                industry=theme,
                as_of_date=as_of_date,
                cutoff_at=cutoff_at,
                workspace_root=settings.workspace_root,
            )
            _parse_policy_search(result, search)
        except (OSError, ValueError, TypeError, LookupError, RuntimeError) as exc:
            record_runtime_failure("policy.history", exc)
            result.trace.append(
                {
                    "provider_id": "ddgs_policy",
                    "source_id": "ddgs",
                    "status": "provider_unavailable",
                    "error_type": type(exc).__name__,
                }
            )
        return search

    def _collect_policy(
        self,
        result: NativeTextSnapshot,
        theme: str,
        constituents: list[dict[str, Any]] | None,
    ) -> None:
        try:
            result.facts.update(
                self.adapter.get_policy_snapshot(
                    theme=theme,
                    constituents=constituents,
                    as_of_date=result.as_of_date,
                )
            )
            _parse_policy_trace(result.facts, result.trace)
        except (OSError, ValueError, TypeError, LookupError, RuntimeError) as exc:
            record_runtime_failure("policy.akshare", exc)
            result.trace.append(
                {
                    "provider_id": "akshare_policy",
                    "source_id": "em_data",
                    "status": "provider_unavailable",
                    **describe_disclosure_error(exc),
                }
            )


def _parse_policy_search(result: NativeTextSnapshot, search: Mapping[str, Any]) -> None:
    result.facts.update(search.get("data") or {})
    result.trace.extend(search.get("_source_trace") or [])
    result.field_sources.update(search.get("field_sources") or {})


def _parse_policy_trace(
    facts: Mapping[str, Any], trace: list[dict[str, object]]
) -> None:
    status = facts.get("policy_query_status")
    trace.append(
        {
            "provider_id": "akshare_policy",
            "source_id": "em_data",
            "status": "no_data"
            if status == "empty"
            else "provider_unavailable"
            if status == "failed"
            else "available",
            **(
                {"query_window": facts["query_window"]}
                if facts.get("query_window")
                else {}
            ),
        }
    )
    trace.extend(
        {"provider_id": "akshare_policy", **row}
        for row in facts.get("provider_attempts") or []
    )


def _parse_policy_availability(
    facts: MutableMapping[str, Any], as_of_date: date | None
) -> bool:
    search_available = any(facts.get("snippets", {}).values())
    available = (
        bool(
            search_available
            or facts.get("policy_signals")
            or facts.get("regulatory_signals")
        )
        if as_of_date is not None
        else any(bool(value) for value in facts.values())
    )
    if search_available:
        facts["policy_query_status"] = "available"
    return available


def _parse_historical_scope(
    sector: str | None,
    symbol: str | None,
    as_of_date: date,
    cutoff_at: datetime | None,
    dependencies: Mapping[str, Mapping[str, Any]] | None,
) -> tuple[str, list[dict[str, object]]]:
    from research_system.market_data.fixed_pit_inputs import fixed_historical_profile

    basic = (dependencies or {}).get("0_basic") or {}
    fixed = fixed_historical_profile(
        dependencies, symbol=symbol, day=as_of_date, cutoff=cutoff_at
    )
    if fixed is not None:
        basic = fixed
    proof = basic.get("_pit_context") or {}
    proved = (
        proof.get("safe") is True
        and proof.get("requested_as_of_date") == as_of_date.isoformat()
    )
    data = (basic.get("data") or {}) if proved else {}
    # The stock code alone is sufficient for bounded disclosures, but not for an industry query.
    theme = str(sector or data.get("industry") or "").strip()
    code = str(symbol or "").split(".")[0]
    constituents: list[dict[str, object]] = (
        [{"code": code, "name": str(data.get("name") or "")}]
        if re.fullmatch(r"\d{6}", code)
        else []
    )
    return theme, constituents
