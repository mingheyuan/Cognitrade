"""TuShare chip-model observations mapped to UZI's chip presentation units."""

from __future__ import annotations

from collections.abc import Mapping
from datetime import date, datetime, time, timedelta
from typing import Protocol, cast
from zoneinfo import ZoneInfo

from research_system.adapters.tushare.queries import Rows, RowSource
from research_system.adapters.vendors.tushare_dimension_router import (
    select_visible_rows,
)
from research_system.common.numbers import scaled_float, to_float
from research_system.common.timeutil import parse_date_prefix, parse_date_prefix_iso


class ChipQueries(RowSource, Protocol):
    @property
    def target(self) -> date: ...

    @property
    def cutoff_at(self) -> datetime | str | None: ...


_FIELDS = (
    ("获利比例", "winner_rate", 0.01),
    ("平均成本", "cost_50pct", 1),
    ("70成本-低", "cost_15pct", 1),
    ("70成本-高", "cost_85pct", 1),
    ("90成本-低", "cost_5pct", 1),
    ("90成本-高", "cost_95pct", 1),
)
_SHANGHAI = ZoneInfo("Asia/Shanghai")


def _chip_rows(q: ChipQueries, ticker: str) -> Rows:
    start = (q.target - timedelta(days=60)).strftime("%Y%m%d")
    response = q.rows(
        "cyq_perf",
        ts_code=ticker,
        start_date=start,
        end_date=q.target.strftime("%Y%m%d"),
        optional=True,
    )
    rows = [
        row
        for row in select_visible_rows(response, q.target, "trade_date")
        if parse_date_prefix(row["trade_date"]) >= start
        and any(to_float(row.get(field)) is not None for _, field, _ in _FIELDS)
    ]
    if q.cutoff_at:
        text = str(q.cutoff_at).replace("Z", "+00:00")
        cutoff = datetime.fromisoformat(text)
        if cutoff.tzinfo is None:
            cutoff = cutoff.replace(tzinfo=_SHANGHAI)
        rows = [
            row
            for row in rows
            if datetime.combine(
                datetime.strptime(
                    parse_date_prefix(row["trade_date"]), "%Y%m%d"
                ).date(),
                time(19),
                _SHANGHAI,
            )
            <= cutoff
        ]
    return sorted(rows, key=lambda row: parse_date_prefix(row["trade_date"]))[-30:]


def _chip_point(row: dict[str, object]) -> dict[str, object]:
    values = {key: scaled_float(row.get(field), scale) for key, field, scale in _FIELDS}
    for percent in (70, 90):
        low, high = values[f"{percent}成本-低"], values[f"{percent}成本-高"]
        if low is not None and high is not None and 0 <= low <= high and high + low > 0:
            # Native UZI expresses concentration as relative width around the median.
            values[f"{percent}集中度"] = (high - low) / (high + low)
    return {"日期": parse_date_prefix_iso(row["trade_date"]), **values}


def enrich_kline(
    q: ChipQueries, ticker: str, data: dict[str, object]
) -> dict[str, object]:
    rows = _chip_rows(q, ticker)
    if not rows:
        return data
    history = [_chip_point(row) for row in rows]
    last = history[-1]
    chip = {
        "profit_ratio": last["获利比例"],
        "avg_cost": last["平均成本"],
        "cost_low_70": last["70成本-低"],
        "cost_high_70": last["70成本-高"],
        "concentration_70": last.get("70集中度"),
        "concentration_90": last.get("90集中度"),
        "history_30d": history,
        "model_basis": "tushare_community_chip_model; UZI median-cost/concentration units",
        "observed_date": last["日期"],
        "weighted_average_cost": to_float(rows[-1].get("weight_avg")),
    }
    data = {**data, "chip_distribution": chip}
    provenance: dict[str, object] = {}
    existing = cast(Mapping[str, object] | None, data.get("_field_provenance"))
    if existing:
        provenance.update(existing)
    for field in chip:
        provenance[f"chip_distribution.{field}"] = {
            "origin": "derived"
            if field
            in {"profit_ratio", "concentration_70", "concentration_90", "history_30d"}
            else "direct",
            "source_interface": "cyq_perf",
            "source_fields": [
                "cyq_perf.winner_rate",
                "cyq_perf.cost_5pct",
                "cyq_perf.cost_15pct",
                "cyq_perf.cost_50pct",
                "cyq_perf.cost_85pct",
                "cyq_perf.cost_95pct",
            ],
            "method": "winner_rate/100; median cost; (upper-lower)/(upper+lower)",
        }
    data["_field_provenance"] = provenance
    return data
