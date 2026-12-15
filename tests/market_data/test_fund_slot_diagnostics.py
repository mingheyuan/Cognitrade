"""Count fund slots from selected snapshots and results for the latest attempt."""

from copy import deepcopy

import pytest

from research_system.market_data.job_diagnostics import (
    fund_gap_dimensions,
    fund_retryable_scope,
    summarize_fund_portfolio,
)


@pytest.mark.parametrize(
    "selection,expected_ready,expected_unassessed",
    [
        ({"symbol": "600001.SH"}, 2, 0),
        ({"symbol": "600001.SH", "items": []}, 0, 2),
        (
            {
                "symbol": "600001.SH",
                "items": [{"dimension": "0_basic", "status": "verified_empty"}],
            },
            1,
            1,
        ),
    ],
)
def test_compact_publication_and_selected_items_have_distinct_meanings(
    selection: dict[str, object],
    expected_ready: int,
    expected_unassessed: int,
) -> None:
    checkpoint = {
        "holdings": [{"symbol": "600001.SH"}],
        "publication_candidate": {"bundles": [selection]},
    }
    before = deepcopy(checkpoint)
    summary = summarize_fund_portfolio(
        checkpoint=checkpoint,
        child_tasks=[],
        dimensions_per_holding=2,
        top_n=1,
        dimension_ids=["0_basic", "2_kline"],
    )
    assert summary["ready_slots"] == expected_ready
    assert summary["unassessed_slots"] == expected_unassessed
    assert checkpoint == before


def test_running_retry_takes_precedence_over_older_failure_even_when_rows_are_reversed() -> (
    None
):
    checkpoint = {
        "holdings": [{"symbol": "600001.SH"}],
        "child_job_ids": ["previous", "new"],
        "child_runs": [{"job_id": "new", "status": "running", "attempt": 2}],
        "last_child_runs": [{"job_id": "previous", "status": "failed", "attempt": 1}],
    }
    rows = [
        {
            "symbol": "600001.SH",
            "dimension": "0_basic",
            "job_id": "new",
            "status": "running",
        },
        {
            "symbol": "600001.SH",
            "dimension": "0_basic",
            "job_id": "previous",
            "status": "failed",
            "retryable": True,
        },
    ]
    summary = summarize_fund_portfolio(
        checkpoint=checkpoint,
        child_tasks=iter(rows),
        dimensions_per_holding=1,
        top_n=1,
    )
    assert summary["active_slots"] == 1
    assert summary["attempt"] == 2
    assert summary["current_child_job_ids"] == ["new"]
    assert summary["by_error_code"] == []
    assert not fund_retryable_scope(checkpoint=checkpoint, child_tasks=rows)


def test_partial_candidate_excludes_available_item_and_merges_retryable_failures() -> (
    None
):
    symbol = "600001.SH"
    checkpoint = {
        "holdings": [{"symbol": symbol}],
        "publication_candidate": {
            "bundles": [
                {
                    "symbol": symbol,
                    "missing_dimensions": ["0_basic", "2_kline"],
                    "items": [
                        {"dimension": "0_basic", "status": "available"},
                        {"dimension": "2_kline", "status": "data_gap"},
                    ],
                }
            ]
        },
    }
    rows = [
        {
            "symbol": symbol,
            "dimension": dimension,
            "status": "failed",
            "retryable": True,
        }
        for dimension in ("0_basic", "2_kline")
    ]
    gaps = fund_gap_dimensions(checkpoint, child_tasks=rows)
    assert gaps == {symbol: ["2_kline"]}
    assert fund_retryable_scope(checkpoint=checkpoint, child_tasks=rows) == gaps
    summary = summarize_fund_portfolio(
        checkpoint=checkpoint,
        child_tasks=rows,
        dimensions_per_holding=2,
        top_n=1,
    )
    assert (
        summary["ready_slots"]
        == summary["missing_slots"]
        == summary["retryable_slots"]
        == 1
    )
    assert summary["by_dimension"][0]["key"] == "2_kline"
