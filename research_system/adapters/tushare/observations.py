"""Select compatible endpoint observations before filling missing fields."""

from __future__ import annotations

import math
from collections.abc import Callable, Iterator, Mapping
from datetime import date

from research_system.adapters.tushare.queries import Rows
from research_system.adapters.vendors.provider_execution import observation_conflicts
from research_system.common.timeutil import parse_date_prefix
from research_system.contracts.native_fields import native_empty_value

_Fields = Mapping[str, object]
_Selector = Callable[[_Fields, _Fields], tuple[_Fields, _Fields]]
compact_date = parse_date_prefix


def has_data(value: object) -> bool:
    # Source selection must agree with native validation: a preferred "—" or
    # "N/A" must not prevent an actual value from a lower-priority source.
    return not native_empty_value(value) and (
        not isinstance(value, float) or math.isfinite(value)
    )


def merge_dimension_fields(primary: _Fields, secondary: _Fields) -> dict[str, object]:
    if observation_conflicts(primary, secondary):
        return dict(primary)
    from research_system.adapters.tushare.margin import select_margin_observation
    from research_system.adapters.vendors.holder_count_history import (
        select_holder_observation,
    )
    from research_system.adapters.vendors.institutional_query_budget import (
        select_institutional_observation,
    )
    from research_system.adapters.vendors.main_fund_flow import (
        select_main_flow_observation,
    )

    selectors: tuple[_Selector, ...] = (
        select_margin_observation,
        select_holder_observation,
        select_institutional_observation,
        select_main_flow_observation,
    )
    for select in selectors:
        primary, secondary = select(primary, secondary)
    result = dict(primary)
    for key, value in secondary.items():
        existing = result.get(key)
        if isinstance(existing, dict) and isinstance(value, dict):
            result[key] = merge_dimension_fields(existing, value)
        elif not has_data(existing) and has_data(value):
            result[key] = value
    return result


def observation_paths(data: _Fields, prefix: str = "") -> Iterator[str]:
    for key, value in data.items():
        path = f"{prefix}.{key}" if prefix else key
        if isinstance(value, dict):
            yield from observation_paths(value, path)
        elif has_data(value):
            yield path


def select_visible_rows(
    rows: Rows, cutoff: date, date_field: str, *, published: bool = False
) -> Rows:
    end = cutoff.strftime("%Y%m%d")
    result = []
    for row in rows:
        point = compact_date(row.get(date_field))
        if len(point) != 8 or point > end:
            continue
        if published:
            announced = max(
                compact_date(row.get("f_ann_date")), compact_date(row.get("ann_date"))
            )
            if len(announced) != 8 or announced > end:
                continue
        result.append(row)
    return result
