from __future__ import annotations

from datetime import date, datetime
from typing import Any

from research_system.adapters.vendors.akshare_capital_flow_adapter import (
    AkShareCapitalFlowAdapter,
)
from research_system.adapters.vendors.efinance_capital_flow_adapter import (
    EFinanceCapitalFlowAdapter,
)
from research_system.adapters.vendors.market_router import MarketRouter
from research_system.adapters.vendors.provider_execution import (
    execute_provider_chain,
    failure_facts,
)
from research_system.adapters.vendors.provider_registry import (
    ProviderSpec,
    VendorProviderRegistry,
)
from research_system.adapters.vendors.tushare_signal_adapter import (
    TuShareCapitalFlowAdapter,
)
from research_system.adapters.vendors.tushare_adapter_config import configured_tushare_adapters
from research_system.schemas.snapshots import SnapshotSource, VerifiedSnapshot
from research_system.adapters.vendors.uzi_request_timeout import uzi_request_timeout_scope
from research_system.adapters.vendors.akshare_margin_adapter import AkShareMarginAdapter
from research_system.adapters.vendors.provider_execution import _load_remaining_source
from research_system.adapters.vendors.main_fund_flow import normalize_main_fund_flow


# Core fields, paginated fund history and exchange margin fallback each have
# bounded time; the collector leaves room for returning their diagnostics.
from research_system.adapters.vendors.institutional_query_budget import (
    CAPITAL_FLOW_CHAIN_BUDGET_SECONDS, SOURCE_BUDGETS, INSTITUTIONAL_BUDGETS,
)


class CapitalFlowSnapshotSkill:
    skill_name = "capital_flow_snapshot_skill"

    def __init__(
        self,
        provider_registry: VendorProviderRegistry | None = None,
        market_router: MarketRouter | None = None,
    ) -> None:
        self.provider_registry = provider_registry
        self.market_router = market_router or MarketRouter()
        self.adapter = AkShareCapitalFlowAdapter()
        self.adapters: dict[str, Any] = {"akshare_capital_flow": self.adapter,
                                         "akshare_margin": AkShareMarginAdapter()}
        if provider_registry:
            provider_chain = provider_registry.get_provider_chain(
                "capital_flow", "cn_equity"
            )
            if provider_registry.get("efinance_capital_flow") in provider_chain:
                self.adapters["efinance_capital_flow"] = EFinanceCapitalFlowAdapter()
            self.adapters.update(configured_tushare_adapters(provider_registry.settings, "capital_flow", TuShareCapitalFlowAdapter))

    def run(
        self,
        *,
        query: str,
        symbol: str | None = None,
        as_of_date: date | None = None,
        cutoff_at: datetime | None = None,
    ) -> dict[str, Any]:
        snapshot_date = (as_of_date or date.today()).isoformat()
        provider_chain = (
            self.provider_registry.get_provider_chain("capital_flow", "cn_equity")
            if self.provider_registry
            else [
                ProviderSpec(
                    provider_id="akshare_capital_flow",
                    source_id="akshare",
                    vendor_name="akshare",
                    markets=("cn_equity",),
                    dims=("capital_flow",),
                    access="sdk",
                )
            ]
        )
        # Dimension overrides for legacy money-flow sources must not remove
        # the field-specific third fallback requested for margin_recent.
        margin_provider = (self.provider_registry.get("akshare_margin") if self.provider_registry else
            ProviderSpec(provider_id="akshare_margin", source_id="akshare", vendor_name="akshare",
                         markets=("cn_equity",), dims=("capital_flow",), access="sdk"))
        preferred = [p for p in provider_chain if p.source_id in {"tushare_proxy", "tushare"}]
        tail = [p for p in provider_chain if p.source_id not in {"tushare_proxy", "tushare"}
                and p.provider_id != "akshare_margin"]
        provider_chain = preferred + ([margin_provider] if margin_provider else []) + tail
        provider_trace = [
            {
                "provider_id": item.provider_id,
                "source_id": item.source_id,
                "status": "configured",
            }
            for item in provider_chain
        ] or [
            {
                "provider_id": "akshare_capital_flow",
                "source_id": "akshare",
                "status": "configured",
            }
        ]
        if not symbol:
            primary_source = SnapshotSource(
                skill=self.skill_name,
                vendor=self.adapter.vendor_name,
                from_cache=False,
                provider_id="akshare_capital_flow",
                source_id="akshare",
                chain_position=0,
                dim="capital_flow",
            )
            return VerifiedSnapshot(
                snapshot_type="capital_flow",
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
        def load(provider_id, adapter):
            kwargs = {"symbol": symbol, "as_of_date": as_of_date}
            if isinstance(adapter, (TuShareCapitalFlowAdapter, AkShareMarginAdapter)):
                kwargs["cutoff_at"] = cutoff_at
            source = next(p.source_id for p in provider_chain if p.provider_id == provider_id)
            if isinstance(adapter, TuShareCapitalFlowAdapter):
                kwargs["query_budget_seconds"] = 22.0 if source == "tushare_proxy" else 6.0
                kwargs["institutional_budget_seconds"] = INSTITUTIONAL_BUDGETS.get(source, 30.0)
            budget = SOURCE_BUDGETS.get(provider_id, SOURCE_BUDGETS.get(source, 5.0))
            with uzi_request_timeout_scope(total_timeout_seconds=budget):
                facts = _load_remaining_source(lambda: adapter.get_capital_flow_snapshot(**kwargs))
                facts = normalize_main_fund_flow(facts, as_of_date=as_of_date)
                if provider_id in {"akshare_capital_flow", "efinance_capital_flow"} and (
                    facts.get("main_flow_coverage") or {}
                ).get("status") == "no_valid_observations":
                    # A returned row with no usable main-flow amount must not
                    # stop the legacy fallback tail merely because it has a date.
                    facts["availability"] = "no_data"
                return facts

        with uzi_request_timeout_scope(total_timeout_seconds=CAPITAL_FLOW_CHAIN_BUDGET_SECONDS):
            execution = execute_provider_chain(
                merge_preferred=True,
                bounded_loaders=True,
                continue_after=frozenset({"akshare_margin"}),
                skip_if=lambda provider, facts: provider.provider_id == "akshare_margin" and bool(facts.get("margin_recent")),
                providers=provider_chain,
                loaders={provider_id: (lambda current=adapter, identity=provider_id: load(identity, current))
                         for provider_id, adapter in self.adapters.items()},
            )
        if not execution.facts.get("margin_coverage"):
            # Explicitly prevent the pinned native all-market slice from
            # reappearing if every valid target-stock source is unavailable.
            from research_system.adapters.vendors.tushare_margin import POLICY
            execution.facts["margin_coverage"] = {"policy": POLICY, "status": "sources_unavailable"}
        if not execution.facts.get("holder_count_coverage"):
            from research_system.adapters.vendors.holder_count_history import POLICY as HOLDER_POLICY
            execution.facts["holder_count_coverage"] = {"policy": HOLDER_POLICY, "status": "sources_unavailable"}
        selected = execution.provider or provider_chain[0]
        position = (
            execution.chain_position if execution.chain_position is not None else 0
        )
        primary_source = SnapshotSource(
            skill=self.skill_name,
            vendor=selected.vendor_name,
            from_cache=False,
            provider_id=selected.provider_id,
            source_id=selected.source_id,
            chain_position=position,
            dim="capital_flow",
        )
        available = execution.availability == "available"
        return VerifiedSnapshot(
            snapshot_type="capital_flow",
            symbol=symbol,
            query=query,
            snapshot_date=snapshot_date,
            facts=execution.facts,
            source=primary_source,
            primary_source=primary_source,
            fallback_sources=[primary_source.model_copy(update={"vendor": p.vendor_name, "provider_id": p.provider_id,
                "source_id": p.source_id, "chain_position": i}) for i, p in enumerate(provider_chain)
                if i > 0 and p.provider_id in execution.contributing_provider_ids]
            or ([primary_source] if execution.fallback_applied else []),
            fallback_applied=execution.fallback_applied,
            field_sources=execution.field_sources,
            source_confidence=self.provider_registry.source_confidence(selected)
            if self.provider_registry
            else "medium",
            source_trace=execution.trace,
            degraded=not available,
            degrade_reason=None if available else execution.availability,
        ).model_dump(mode="json")
