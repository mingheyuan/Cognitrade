"""Choose whole observations and keep field attribution with the selected endpoint."""

from __future__ import annotations

from collections.abc import Callable, Collection
from dataclasses import dataclass, field
from datetime import date
from typing import cast

from research_system.adapters.tushare.observations import (
    has_data,
    merge_dimension_fields,
    observation_paths,
)
from research_system.adapters.tushare.queries import Rows
from research_system.adapters.vendors.provider_execution import find_field_provenance

Row = dict[str, object]
FieldSources = dict[str, str | Row]
_Complete = Callable[..., tuple[Row, FieldSources, bool]]
_PLEDGE_FIELDS = {
    "pledge",
    "pledges",
    "controller",
    "actual_controller",
    "controller_pledge_coverage",
}
_INSIDER_FIELDS = {"insider_trades_1y", "insider", "insider_trades_coverage"}
_INVENTORY_FIELDS = {
    "inventory",
    "inventory_detail",
    "inventory_policy",
    "inventory_status",
}


def _insider_query_succeeded(data: Row) -> bool:
    coverage = cast(Row | None, data.get("insider_trades_coverage"))
    return coverage is not None and coverage.get("query_status") == "success"


def _attribute_prices(data: Row, provenance: Row) -> None:
    for key in (
        "indicators",
        "stage",
        "ma_align",
        "macd",
        "rsi",
        "ma5",
        "ma20",
        "ma60",
        "ma200",
        "candles_60d",
        "ma20_60d",
        "ma60_60d",
        "close_60d",
        "kline_stats",
    ):
        if has_data(data.get(key)):
            provenance.setdefault(
                key,
                {
                    "origin": "derived",
                    "method": "pinned_uzi_kline_calculation",
                    "source_interface": "daily",
                    "source_fields": [
                        "daily.open",
                        "daily.high",
                        "daily.low",
                        "daily.close",
                        "daily.vol",
                    ],
                },
            )


@dataclass
class PreferredObservations:
    dimension: str
    target: date
    managed_valuation: bool
    managed_governance: bool
    facts: Row = field(default_factory=dict, init=False)
    sources: FieldSources = field(default_factory=dict, init=False)
    primary: str | None = field(default=None, init=False)
    unadjusted: Rows | None = field(default=None, init=False)

    def _discard_group(self, keys: Collection[str]) -> None:
        self.facts = {
            key: value for key, value in self.facts.items() if key not in keys
        }
        self.sources = {
            path: value
            for path, value in self.sources.items()
            if path.split(".")[0] not in keys
        }

    def _select_valuation(self, data: Row) -> Row:
        from research_system.adapters.vendors import uzi_valuation_sources as policy

        prepare: Callable[[Row, date], Row] = policy.prepare_tushare_observation
        positive: Callable[[object], bool] = policy.positive
        data = prepare(data, self.target)
        # A PE cannot acquire another endpoint's classification, date or PB.
        if positive(self.facts.get("industry_pe")):
            data = {
                key: value
                for key, value in data.items()
                if key not in policy.INDUSTRY_OBSERVATION
            }
        elif positive(data.get("industry_pe")):
            self._discard_group(policy.INDUSTRY_OBSERVATION)
        return data if any(has_data(data.get(key)) for key in policy.FIELDS) else {}

    def _select_disclosures(self, data: Row) -> Row:
        from research_system.adapters.vendors.chairman_disclosures import (
            GROUP as chairman_group,
        )

        if has_data(self.facts.get("chairman_turnover")):
            data = {
                key: value for key, value in data.items() if key not in chairman_group
            }
        elif has_data(data.get("chairman_turnover")):
            self._discard_group(chairman_group)
        # Identity, numerator, denominator, ratio and coverage belong together.
        if has_data(self.facts.get("pledge")) or (
            not has_data(data.get("pledge"))
            and self.facts.get("controller_pledge_coverage")
        ):
            data = {
                key: value for key, value in data.items() if key not in _PLEDGE_FIELDS
            }
        elif has_data(data.get("pledge")):
            self._discard_group(_PLEDGE_FIELDS)
        if _insider_query_succeeded(self.facts):
            data = {
                key: value for key, value in data.items() if key not in _INSIDER_FIELDS
            }
        elif _insider_query_succeeded(data):
            self._discard_group(_INSIDER_FIELDS)
        return data

    def prepare(self, data: Row) -> tuple[Row, Row]:
        if self.managed_valuation:
            data = self._select_valuation(data)
        if self.managed_governance:
            data = self._select_disclosures(data)
        provenance = cast(Row, data.pop("_field_provenance", {}))
        original = cast(Rows | None, data.pop("_unadjusted_ohlcv", None))
        if original and self.unadjusted is None:
            self.unadjusted = original
        if self.dimension == "2_kline":
            _attribute_prices(data, provenance)
        return data, provenance

    def accept_empty(self, data: Row, source: str, provider_id: str) -> bool:
        # An empty window cannot displace a higher-priority observed event.
        if self.facts:
            return False
        self.facts = data
        self.sources = dict.fromkeys(data, provider_id)
        self.primary = source
        return True

    def merge(self, data: Row, provenance: Row, source: str, provider_id: str) -> None:
        if (
            self.dimension == "9_futures"
            and has_data(data.get("inventory"))
            and not has_data(self.facts.get("inventory"))
        ):
            self._discard_group(_INVENTORY_FIELDS)
        before = set(observation_paths(self.facts))
        self.facts = merge_dimension_fields(self.facts, data)
        if self.managed_governance and _insider_query_succeeded(self.facts):
            self.facts.setdefault("insider_trades_1y", [])
        for path in set(observation_paths(self.facts)) - before:
            self.sources[path] = self._field_source(provenance, path, provider_id)
        if not self.primary:
            self.primary = source

    def _field_source(self, provenance: Row, path: str, provider_id: str) -> str | Row:
        detail = find_field_provenance(provenance, path)
        if isinstance(detail, dict):
            source: str | Row = {"provider": provider_id, **detail}
        elif self.dimension == "8_materials" and (
            path == "price_trend" or path.startswith("price_trend_details.")
        ):
            source = {
                "provider": provider_id,
                "origin": "derived",
                "method": "arithmetic_mean",
                "source_interface": "fut_daily",
                "source_fields": ["materials_detail[].trend_pct_12m"],
            }
        else:
            source = provider_id
        return source

    def valuation_complete(self) -> bool:
        from research_system.adapters.vendors.uzi_valuation_sources import complete

        evaluate: Callable[[Row], bool] = complete
        return evaluate(self.facts)

    def _finish_valuation(self, code: str, attempts: Rows) -> str:
        from research_system.adapters.vendors.uzi_valuation_sources import (
            POLICY,
            complete_cninfo,
        )

        supplement: _Complete = complete_cninfo
        self.facts, self.sources, acquired = supplement(
            self.facts, self.sources, ticker=code, target=self.target, trace=attempts
        )
        if not self.primary:
            self.primary = "akshare_cninfo" if acquired else "valuation_source_chain"
        return POLICY

    def _finish_governance(self, code: str, attempts: Rows) -> None:
        from research_system.adapters.vendors.chairman_disclosures import (
            POLICY,
            complete_cninfo,
        )

        supplement: _Complete = complete_cninfo
        self.facts, self.sources, acquired = supplement(
            self.facts, self.sources, ticker=code, target=self.target, trace=attempts
        )
        if self.facts:
            self.facts["chairman_source_policy"] = POLICY
        if acquired and not self.primary:
            self.primary = "cninfo"

    def _quality(self) -> str:
        if self.facts.get("observation_status") == "verified_empty":
            return "complete"
        if self.managed_valuation and self.valuation_complete():
            return "complete"
        if self.managed_governance and all(
            has_data(self.facts.get(key))
            for key in ("pledge", "insider_trades_1y", "chairman_turnover")
        ):
            return "complete"
        return "partial"

    def snapshot(
        self, code: str, market: str, suffix: str, attempts: Rows
    ) -> Row | None:
        policy = (
            self._finish_valuation(code, attempts) if self.managed_valuation else None
        )
        if self.managed_governance:
            self._finish_governance(code, attempts)
        if not self.facts and not self.managed_valuation:
            return None
        if self.dimension in {"fund_holders", "6_fund_holders"}:
            from research_system.adapters.tushare.fund_holders import (
                finalize_fund_holders,
            )

            self.facts = finalize_fund_holders(self.facts)
        result: Row = {
            "ticker": code,
            "market": market,
            "data": self.facts,
            "source": f"{self.primary}:{suffix}",
            "fallback": False,
            "_source": {
                "provider_id": f"{self.primary}_{suffix}",
                "source_id": self.primary,
                "vendor": self.primary,
            },
            "_source_trace": list(attempts),
            "field_sources": self.sources,
        }
        if self.unadjusted:
            result["_unadjusted_ohlcv"] = self.unadjusted
        if policy is not None:
            result["_valuation_source_policy"] = policy
        result["_pipeline"] = {
            "dim_key": self.dimension,
            "quality": self._quality(),
            "data_gaps": [],
            "coverage_note": "Preferred sources acquired; native sources may enrich remaining fields",
        }
        return result
