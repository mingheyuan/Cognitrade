"""Source traces and result assembly shared by policy, event and sentiment skills."""

from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from datetime import date, datetime
from typing import Any, Literal, Protocol

from research_system.adapters.vendors.provider_execution import failure_facts
from research_system.adapters.vendors.provider_registry import VendorProviderRegistry
from research_system.common.records import parse_record, parse_values
from research_system.runtime.event_store import record_runtime_failure
from research_system.runtime.platform.settings import Settings
from research_system.schemas.snapshots import SnapshotSource, VerifiedSnapshot

TextDimension = Literal["events", "sentiment", "policy"]
SourceReader = Callable[[], Mapping[str, Any]]


class PreferredDimension(Protocol):
    def __call__(
        self,
        dimension: str,
        ticker: str,
        fallback: Callable[[], dict[str, object]],
        *,
        as_of_date: date | None,
        settings: Settings | None,
        dependencies: Mapping[str, object],
    ) -> Mapping[str, Any]: ...


_DIMENSIONS: dict[TextDimension, str] = {
    "events": "15_events",
    "sentiment": "17_sentiment",
    "policy": "13_policy",
}


@dataclass(frozen=True)
class TextRequest:
    kind: TextDimension
    skill: str
    query: str
    symbol: str | None
    as_of_date: date | None
    cutoff_at: datetime | None

    def collect(
        self,
        registry: VendorProviderRegistry | None,
        dependencies: Mapping[str, Mapping[str, Any]] | None,
        read_native: Callable[[Mapping[str, Any] | None], dict[str, object]],
    ) -> dict[str, object]:
        from domain_packs.finance_ashare.vendor.uzi_3_9_2.source_priority import (
            run_preferred_dimension,
        )

        basic = None
        if self.as_of_date is not None and (self.symbol or self.kind == "policy"):
            basic = self._parse_historical_basic(dependencies, self.as_of_date)
        if not self.symbol:
            return read_native(basic)
        preferred: Mapping[str, object]
        if self.as_of_date is None and dependencies:
            preferred = dependencies
        elif basic is not None:
            preferred = {"0_basic": basic}
        else:
            preferred = {}
        if self.cutoff_at is not None:
            preferred = {**preferred, "_tushare_cutoff_at": self.cutoff_at.isoformat()}

        original: dict[str, object] = {}

        def read_observation() -> dict[str, object]:
            original.update(read_native(basic))
            return _native_observation(original)

        select: PreferredDimension = run_preferred_dimension
        result = select(
            _DIMENSIONS[self.kind],
            self.symbol,
            read_observation,
            as_of_date=self.as_of_date,
            settings=registry.settings if registry else None,
            dependencies=preferred,
        )
        return self._parse_priority_result(result, original)

    def _parse_historical_basic(
        self,
        dependencies: Mapping[str, Mapping[str, Any]] | None,
        day: date,
    ) -> Mapping[str, Any] | None:
        from research_system.market_data.fixed_pit_inputs import (
            fixed_historical_profile,
        )

        fixed = fixed_historical_profile(
            dependencies,
            symbol=self.symbol,
            day=day,
            cutoff=self.cutoff_at,
        )
        if fixed is not None:
            return fixed
        basic = dependencies.get("0_basic") if dependencies else None
        proof = basic.get("_pit_context") if basic else None
        # Ordinary dependencies carry a date proof, not an identity-bound receipt.
        if (
            proof
            and proof.get("safe") is True
            and proof.get("requested_as_of_date") == day.isoformat()
        ):
            return basic
        return None

    def _parse_priority_result(
        self,
        result: Mapping[str, Any],
        original: dict[str, object],
    ) -> dict[str, object]:
        meta = result.get("_source") or {}
        trace = parse_values(result.get("_source_trace"))
        if meta.get("source_id") not in {"tushare_proxy", "tushare"}:
            return {**original, "source_trace": trace}
        source = SnapshotSource(
            skill=self.skill,
            vendor=meta.get("vendor") or meta["source_id"],
            provider_id=meta["provider_id"],
            source_id=meta["source_id"],
            chain_position=0,
            dim=self.kind,
        )
        partial = (result.get("_pipeline") or {}).get("quality") == "partial"
        return VerifiedSnapshot(
            snapshot_type=self.kind,
            symbol=self.symbol,
            query=self.query,
            snapshot_date=(self.as_of_date or date.today()).isoformat(),
            facts={
                **parse_record(result.get("data")),
                "availability": "available",
                "_uzi_raw_result": result,
            },
            source=source,
            primary_source=source,
            source_trace=trace,
            field_sources=parse_record(result.get("field_sources")),
            degraded=partial,
            degrade_reason="partial_source_coverage" if partial else None,
        ).model_dump(mode="json")


def _native_observation(snapshot: Mapping[str, Any]) -> dict[str, object]:
    source = snapshot["primary_source"]
    return {
        "data": {
            key: value
            for key, value in snapshot["facts"].items()
            if not key.startswith("_")
            and key not in {"availability", "data_gap", "degrade_reason"}
        },
        "source": source["provider_id"],
        "_source": source,
        "_source_trace": list(snapshot["source_trace"]),
        "field_sources": dict(snapshot["field_sources"]),
    }


@dataclass
class NativeTextSnapshot:
    kind: TextDimension
    skill: str
    query: str
    symbol: str | None
    as_of_date: date | None
    snapshot_date: str = field(init=False)
    facts: dict[str, object] = field(default_factory=dict, init=False)
    trace: list[dict[str, object]] = field(default_factory=list, init=False)
    field_sources: dict[str, str | dict[str, object]] = field(
        default_factory=dict, init=False
    )

    def __post_init__(self) -> None:
        self.snapshot_date = (self.as_of_date or date.today()).isoformat()

    def configured_sources(
        self, registry: VendorProviderRegistry | None
    ) -> list[dict[str, object]]:
        market = "cn_sector" if self.kind == "policy" else "cn_equity"
        providers = registry.get_provider_chain(self.kind, market) if registry else []
        if providers:
            return [
                {
                    "provider_id": item.provider_id,
                    "source_id": item.source_id,
                    "status": "configured",
                }
                for item in providers
            ]
        return [
            {
                "provider_id": f"akshare_{self.kind}",
                "source_id": "cninfo_events" if self.kind == "events" else "akshare",
                "status": "configured",
            }
        ]

    def missing_scope(
        self, vendor: str, configured: list[dict[str, object]]
    ) -> dict[str, object]:
        scope = "sector" if self.kind == "policy" else "symbol"
        source = SnapshotSource(
            skill=self.skill,
            vendor=vendor,
            from_cache=False,
            provider_id=f"akshare_{self.kind}",
            source_id="akshare",
            chain_position=0,
            dim=self.kind,
        )
        return VerifiedSnapshot(
            snapshot_type=self.kind,
            symbol=self.symbol if scope == "sector" else None,
            query=self.query,
            snapshot_date=self.snapshot_date,
            facts={**failure_facts("no_data"), "missing_scope": scope},
            source=source,
            primary_source=source,
            missing_fields=[scope],
            source_trace=configured,
            degraded=True,
            degrade_reason=f"{scope}_missing",
        ).model_dump(mode="json")

    def add_news(self, read: SourceReader) -> None:
        provider = f"uzi_news_{self.kind}"
        if self.as_of_date is not None:
            self.trace.append(
                {
                    "provider_id": provider,
                    "source_id": "uzi_news_http",
                    "status": "not_queried",
                    "reason_code": "current_only"
                    if self.kind == "events"
                    else "unbounded_news",
                    **({} if self.kind == "events" else {"error_type": None}),
                }
            )
            return
        try:
            self._parse_news(read())
        except (OSError, ValueError, TypeError, LookupError, RuntimeError) as exc:
            record_runtime_failure(f"{self.kind}.news", exc)
            self.trace.append(
                {
                    "provider_id": provider,
                    "source_id": "uzi_news_http",
                    "status": "provider_unavailable",
                    **({} if self.kind == "events" else {"reason_code": None}),
                    "error_type": type(exc).__name__,
                }
            )

    def _parse_news(self, news: Mapping[str, Any]) -> None:
        self.facts["news_multi_source"] = news.get("sources") or {}
        self.trace.extend(parse_values(news.get("source_trace")))

    def add_search(self, field_name: str, read: SourceReader) -> None:
        provider = f"ddgs_{self.kind}"
        if self.as_of_date is not None:
            # Historical policy has a separate, date-bounded search.
            if self.kind != "policy":
                self.trace.append(
                    {
                        "provider_id": provider,
                        "source_id": "ddgs",
                        "status": "not_queried",
                        "reason_code": "unbounded_search",
                        **({"error_type": None} if self.kind == "sentiment" else {}),
                    }
                )
            return
        try:
            self._parse_search(field_name, provider, read())
        except Exception as exc:  # noqa: BLE001 - Optional third-party search must not discard independent disclosures.
            record_runtime_failure(f"{self.kind}.search", exc)
            self.trace.append(
                {
                    "provider_id": provider,
                    "source_id": "ddgs",
                    "status": "provider_unavailable",
                    **({"reason_code": None} if self.kind == "sentiment" else {}),
                    "error_type": type(exc).__name__,
                }
            )

    def _parse_search(
        self, field_name: str, provider: str, web: Mapping[str, Any]
    ) -> None:
        self.facts[field_name] = web.get("results") or []
        rows = web.get("source_trace") or [
            {
                "provider_id": provider,
                "source_id": "ddgs",
                "status": "available",
                "count": web.get("result_count", 0),
            }
        ]
        self.trace.extend(rows if self.kind == "policy" else list(rows))

    def finish(
        self, *, available: bool, high_confidence: bool, theme: str | None
    ) -> dict[str, object]:
        default_source = "cninfo" if self.kind == "events" else "ddgs"
        source = SnapshotSource(
            skill=self.skill,
            vendor=f"uzi_{self.kind}",
            from_cache=False,
            provider_id=f"uzi_{self.kind}_multi",
            source_id=next(
                (
                    str(row.get("source_id"))
                    for row in self.trace
                    if row.get("status") == "available"
                ),
                default_source,
            ),
            chain_position=0,
            dim=self.kind,
        )
        gap = (
            "event_sources_empty"
            if self.kind == "events"
            else f"{self.kind}_sources_empty"
        )
        return VerifiedSnapshot(
            snapshot_type=self.kind,
            symbol=self.symbol,
            query=self.query,
            snapshot_date=self.snapshot_date,
            sector=theme,
            theme=theme,
            facts={
                **self.facts,
                "availability": "available" if available else "data_gap",
                "data_gap": [] if available else [gap],
            },
            source=source,
            primary_source=source,
            source_confidence="high"
            if high_confidence
            else "medium"
            if available
            else "low",
            source_trace=self.trace,
            field_sources=self.field_sources,
            degraded=not available,
            degrade_reason=None if available else "no_data",
        ).model_dump(mode="json")
