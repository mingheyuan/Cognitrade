from copy import deepcopy
from datetime import date

from research_system.adapters.tushare import observations
from research_system.adapters.tushare.queries import Rows
from research_system.adapters.vendors import tushare_dimension_router as router


def test_router_and_collectors_share_field_selection() -> None:
    assert router.has_data is observations.has_data
    assert router.compact_date is observations.compact_date
    assert router.merge_dimension_fields is observations.merge_dimension_fields
    assert router.select_visible_rows is observations.select_visible_rows


def test_compatible_nested_fields_keep_observed_zero_and_fill_gaps() -> None:
    first = {"facts": {"zero": 0, "ratio": "—", "note": "A"}}
    second = {"facts": {"zero": 8, "ratio": 2.5, "note": "B", "missing": "N/A"}}
    untouched = deepcopy((first, second))
    merged = observations.merge_dimension_fields(first, second)
    assert merged == {"facts": {"zero": 0, "ratio": 2.5, "note": "A"}}
    assert list(observations.observation_paths(merged)) == [
        "facts.zero",
        "facts.ratio",
        "facts.note",
    ]
    assert (first, second) == untouched


def test_margin_history_and_coverage_move_as_one_group() -> None:
    first = {"margin_coverage": {"state": "partial"}, "name": "公司"}
    second = {
        "margin_recent": [{"date": "2026-09-23"}],
        "margin_coverage": {"state": "complete"},
    }
    merged = observations.merge_dimension_fields(first, second)
    assert merged == {"name": "公司", **second}


def test_financial_visibility_uses_later_announcement() -> None:
    rows: Rows = [
        {"end_date": "2026-06-30", "ann_date": "20260910", "f_ann_date": "20260925"},
        {"end_date": "2026-06-30", "ann_date": "20260924", "f_ann_date": "20260909"},
    ]
    assert (
        observations.select_visible_rows(
            rows, date(2026, 9, 24), "end_date", published=True
        )
        == rows[1:]
    )
