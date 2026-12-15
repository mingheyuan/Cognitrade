"""Route selection, chain order and shared skill envelopes with no external calls."""

from datetime import date
from pathlib import Path
from unittest.mock import patch

import pytest

from domain_packs.finance_ashare.skills.capital_flow_snapshot.skill import (
    CapitalFlowSnapshotSkill,
)
from domain_packs.finance_ashare.skills.lhb_snapshot.skill import LHBSnapshotSkill
from research_system.adapters.tushare import router
from research_system.adapters.tushare.queries import Rows
from research_system.adapters.vendors import tushare_dimension_router as public
from research_system.configuration import Settings


def test_native_and_adapter_router_entry_points_match() -> None:
    assert public.collect_preferred_dimension is router.collect_preferred_dimension
    assert public.SUPPORTED_DIMENSIONS is router.SUPPORTED_DIMENSIONS


@pytest.mark.parametrize(
    ("dim", "symbol", "reason"),
    [
        ("19_contests", "600000.SH", "no_equivalent_api"),
        ("13_policy", "AAPL.US", "market_not_supported"),
        ("unlisted", "600000.SH", "unknown_dimension"),
    ],
)
def test_unsupplied_dimensions_record_both_endpoints_without_query(
    tmp_path: Path, dim: str, symbol: str, reason: str
) -> None:
    settings = Settings.from_env(tmp_path).model_copy(
        update={"tushare_proxy_token": "proxy", "tushare_token": "official"}
    )
    trace: Rows = []
    with patch.object(router, "create_tushare_client") as create:
        result = public.collect_preferred_dimension(
            dim, symbol, settings=settings, trace=trace
        )
    assert result is None
    create.assert_not_called()
    assert [(row["source_id"], row["reason"]) for row in trace] == [
        ("tushare_proxy", reason),
        ("tushare", reason),
    ]


@pytest.mark.parametrize("dimension", ["12_capital_flow", "16_lhb"])
def test_data_gap_preserves_diagnostics_and_selected_skill(
    tmp_path: Path, dimension: str
) -> None:
    settings = Settings.from_env(tmp_path)
    trace: Rows = [{"prior": "missing"}]
    facts = {
        "availability": "data_gap",
        "message": "incomplete",
        "data_gap": True,
        "coverage": {"count": 0},
    }
    source = {"source_id": "test_source"}
    response = {
        "source": source,
        "facts": facts,
        "source_trace": [{"api": "fixture"}],
        "field_sources": {"coverage": "test_source"},
    }
    skill = (
        CapitalFlowSnapshotSkill if dimension == "12_capital_flow" else LHBSnapshotSkill
    )
    with patch.object(skill, "run", return_value=response) as run:
        result = public.collect_preferred_dimension(
            dimension,
            "600000.SH",
            as_of_date="2026-09-24",
            settings=settings,
            trace=trace,
        )
    assert run.call_args.kwargs["as_of_date"] == date(2026, 9, 24)
    assert result is not None
    assert result["_source"] == source
    assert (
        result["_source_trace"] == trace == [{"prior": "missing"}, {"api": "fixture"}]
    )
    assert result["field_sources"] == response["field_sources"]
    if dimension == "12_capital_flow":
        assert result["data"] == {"coverage": {"count": 0}}
        assert result["_pipeline"] == {"quality": "partial"}
    else:
        assert result["data"] == facts
        assert result["error"] == "LHB observation coverage is incomplete"
