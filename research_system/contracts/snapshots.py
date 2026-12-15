"""Read-only views of native snapshot fields. Persisted payloads remain hash inputs."""

from __future__ import annotations

from collections.abc import Iterator, Mapping
from dataclasses import dataclass
from typing import TypeAlias

from pydantic import BaseModel, ConfigDict

# Native percentages, unit-bearing amounts and evidence labels are significant.
ReportedNumber: TypeAlias = int | float | str


class SnapshotFields(BaseModel):
    model_config = ConfigDict(frozen=True, strict=True, extra="ignore")


class BasicSnapshot(SnapshotFields):
    code: str | None = None
    name: str | None = None
    industry: str | None = None
    price: ReportedNumber | None = None
    market_cap: ReportedNumber | None = None
    pe_ttm: ReportedNumber | None = None
    pb: ReportedNumber | None = None


class FinancialsSnapshot(SnapshotFields):
    roe: ReportedNumber | None = None
    net_margin: ReportedNumber | None = None
    gross_margin: ReportedNumber | None = None
    revenue_growth: ReportedNumber | None = None
    financial_years: list[int | str] | None = None
    revenue_history: list[ReportedNumber | None] | None = None
    net_profit_history: list[ReportedNumber | None] | None = None
    roe_history: list[ReportedNumber | None] | None = None


@dataclass(frozen=True, slots=True)
class KlineSnapshot:
    # Only the top-level series is eligible for execution. Native bars may
    # establish availability but must never replace the unadjusted series.
    ohlcv: list[object] | None
    raw_ohlcv: list[object] | None
    ohlcv_adjustment: str | None

    @classmethod
    def from_payload(cls, payload: Mapping[str, object]) -> KlineSnapshot:
        raw = payload.get("raw")
        bars = payload.get("ohlcv")
        raw_bars = adjustment = None
        if isinstance(raw, Mapping):
            raw_bars = raw.get("ohlcv")
            adjustment = raw.get("ohlcv_adjustment")
        # The availability contract only accepts a list in either location.
        return cls(
            ohlcv=bars if isinstance(bars, list) else None,
            raw_ohlcv=raw_bars if isinstance(raw_bars, list) else None,
            ohlcv_adjustment=str(adjustment) if adjustment is not None else None,
        )

    def uses_unadjusted_prices(self, coverage_basis: object) -> bool:
        basis = coverage_basis or self.ohlcv_adjustment
        return basis is not None and str(basis).lower() in {"none", "unadjusted", "raw"}

    @property
    def execution_rows(self) -> Iterator[Mapping[str, object]]:
        if self.ohlcv is not None:
            for row in self.ohlcv:
                if isinstance(row, dict):
                    yield row

    @property
    def has_bars(self) -> bool:
        return bool(self.ohlcv or self.raw_ohlcv)


class ValuationSnapshot(SnapshotFields):
    pe: ReportedNumber | None = None
    pb: ReportedNumber | None = None
    pe_quantile: ReportedNumber | None = None
    pb_quantile: ReportedNumber | None = None
    industry_pe: ReportedNumber | None = None
    dcf: ReportedNumber | None = None


class CapitalFlowSnapshot(SnapshotFields):
    northbound: dict[str, object] | list[object] | None = None
    margin_recent: list[object] | None = None
    holder_count_history: list[object] | None = None
    main_fund_flow_20d: list[object] | None = None
    institutional_history: dict[str, object] | None = None


class FuturesSnapshot(SnapshotFields):
    linked_contract: str | None = None
    price_trend: ReportedNumber | None = None
    inventory: ReportedNumber | None = None
    contract_mapping: dict[str, object] | None = None
    prices: list[object] | None = None
    contract_trend: ReportedNumber | None = None


Snapshot: TypeAlias = (
    BasicSnapshot | FinancialsSnapshot | KlineSnapshot | ValuationSnapshot | CapitalFlowSnapshot | FuturesSnapshot
)
