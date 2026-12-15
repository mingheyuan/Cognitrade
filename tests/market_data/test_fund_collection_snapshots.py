"""Review persisted evidence before reusing a fund's ranked holdings."""

from copy import deepcopy
from unittest.mock import patch

import pytest
from pydantic import ValidationError

from research_system.market_data import fund_collection_snapshots
from research_system.market_data.fund_collection_snapshots import FundSnapshot
from research_system.market_data.fund_holdings_adapter import (
    FundTopHoldingsSnapshotAdapter,
)
from research_system.market_data.fund_holdings_contracts import (
    validate_fund_top_holdings_ingest,
)
from research_system.market_data.models import MarketDataSnapshot
from tests.market_data.test_fund_holdings_foundation import (
    AS_OF,
    OBSERVED,
    direct_skill_output,
)


def test_audited_and_new_holdings_are_identical_without_a_second_parse() -> None:
    ingest = FundTopHoldingsSnapshotAdapter().adapt(
        direct_skill_output(),
        fund_code="020464",
        as_of_date=AS_OF,
        observed_at=OBSERVED,
    )
    row = MarketDataSnapshot(payload_json=ingest.payload)
    expected = FundSnapshot(row, None).parse_holdings()
    audited = validate_fund_top_holdings_ingest(ingest)
    with patch.object(fund_collection_snapshots, "validate_fund_top_holdings_payload") as validate:
        assert FundSnapshot(row, audited).parse_holdings() == expected
    validate.assert_not_called()
    assert [holding["rank"] for holding in expected] == list(range(1, 11))


@pytest.mark.parametrize("damage", ["identity", "duplicate", "count", "market", "status"])
def test_invalid_raw_disclosure_is_rejected_by_the_contract(damage: str) -> None:
    ingest = FundTopHoldingsSnapshotAdapter().adapt(
        direct_skill_output(),
        fund_code="020464",
        as_of_date=AS_OF,
        observed_at=OBSERVED,
    )
    payload = deepcopy(ingest.payload)
    rows = payload["holdings"]
    if damage == "count":
        rows.pop()
    elif damage == "duplicate":
        rows[1] = {**rows[0], "rank": 2, "source_rank": 2}
    elif damage == "market":
        rows[1]["market"] = "HK_EQUITY"
    elif damage == "status":
        rows[1]["status"] = "missing"
    else:
        rows[1]["symbol"] = "INVALID"
    with pytest.raises(ValidationError):
        FundSnapshot(MarketDataSnapshot(payload_json=payload), None).parse_holdings()
