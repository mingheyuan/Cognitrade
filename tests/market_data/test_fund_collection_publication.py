"""Fund freeze candidates keep the original valuation window and portfolio membership."""

from datetime import UTC, date, datetime, timedelta

import pytest

from research_system.market_data.collection_jobs import CollectionJobError
from research_system.market_data.collection_publication import FreezeWindow
from research_system.market_data.fund_collection_publication import (
    parse_portfolio_symbols,
    publication_fields,
)
from research_system.market_data.models import MarketDataCollectionJob


def test_saved_cutoff_precedes_current_or_historical_inference() -> None:
    as_of = date(2025, 5, 9)
    evaluated = datetime(2025, 5, 10, 6, tzinfo=UTC)
    saved = evaluated - timedelta(days=1)
    window = FreezeWindow.from_db(
        {
            "evaluated_at": evaluated.isoformat(),
            "bundles": [
                {"symbol": "600001.SH", "as_of_date": "2025-05-09", "cutoff_at": "2025-05-09T06:00:00Z"}
            ],
        },
        None,
    )
    assert window.cutoff_for("600001.SH", as_of, evaluated.date()) == saved
    assert window.cutoff_for("600002.SH", as_of, evaluated.date()) is None
    assert window.cutoff_for("600002.SH", evaluated.date(), evaluated.date()) == evaluated


def test_portfolio_symbols_keep_holding_order_and_reject_normalized_duplicates() -> None:
    rows = [{"symbol": f" 60000{index}.sh "} for index in reversed(range(10))]
    assert parse_portfolio_symbols({"holdings": rows}) == [
        f"60000{index}.SH" for index in reversed(range(10))
    ]
    rows[-1] = {"symbol": "600009.SH"}
    with pytest.raises(CollectionJobError) as error:
        parse_portfolio_symbols({"holdings": rows})
    assert error.value.code == "fund_top_holdings_contract_gap"


@pytest.mark.parametrize(
    "published,recovery,expected",
    [
        (True, "running", "frozen"),
        (False, "cancelling", "awaiting_recovery"),
        (False, "completed", "ready_degraded"),
    ],
)
def test_recovery_blocks_confirmation_until_settled(
    published: bool, recovery: str, expected: str
) -> None:
    row = MarketDataCollectionJob(status="partial")
    fields = publication_fields(
        row,
        {
            "publication_candidate": {"degraded": True},
            "publication": {"status": "published" if published else "pending_confirmation"},
            "agent_recovery": {"status": recovery},
        },
    )
    assert fields["freeze_status"] == expected
    assert fields["can_confirm_freeze"] is (expected == "ready_degraded")
