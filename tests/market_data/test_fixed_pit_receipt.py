from __future__ import annotations

from copy import deepcopy
from datetime import UTC, date, datetime, timedelta

import pytest

from research_system.market_data.fixed_pit_inputs import (
    bind_pit_input,
    fixed_historical_profile,
    validate_pit_input,
)

DAY = date(2026, 11, 12)
CUTOFF = datetime(2026, 11, 12, 8, tzinfo=UTC)
SYMBOL = "600000.SH"


@pytest.fixture
def bound_profile() -> dict[str, object]:
    raw: dict[str, object] = {"data": {"name": "name"}, "_pit_context": {"old": True}}
    original = deepcopy(raw)
    result = bind_pit_input(
        raw,
        symbol=SYMBOL,
        dimension="0_basic",
        day=DAY,
        cutoff=CUTOFF,
        identity={"snapshot_id": "snapshot", "snapshot_hash": "a" * 64},
        industry_basis="issuer_disclosure",
    )
    assert original == raw
    assert result["data"] is not raw["data"]
    return result


def test_normalized_ticker_preserves_bound_receipt(
    bound_profile: dict[str, object],
) -> None:
    profile = fixed_historical_profile(
        {"0_basic": bound_profile}, symbol="600000", day=DAY
    )
    assert profile == bound_profile
    assert profile is not None
    assert profile["data"] is not bound_profile["data"]
    receipt = validate_pit_input(
        profile, symbol=SYMBOL, dimension="0_basic", day=DAY, cutoff=CUTOFF
    )
    assert receipt is not profile["_pit_context"]
    assert receipt["industry_basis"] == "issuer_disclosure"
    assert receipt["symbol"] == SYMBOL
    assert "old" not in receipt


@pytest.mark.parametrize("change", ["symbol", "data", "day", "cutoff"])
def test_binding_rejects_substitution(
    bound_profile: dict[str, object], change: str
) -> None:
    if change == "data":
        bound_profile["data"] = {"name": "other"}
    reason = "symbol_mismatch" if change == "symbol" else "invalid"
    with pytest.raises(ValueError, match=f"^fixed_pit_binding_{reason}$"):
        fixed_historical_profile(
            {"0_basic": bound_profile},
            symbol="600001.SH" if change == "symbol" else SYMBOL,
            day=DAY + timedelta(days=1) if change == "day" else DAY,
            cutoff=CUTOFF + timedelta(minutes=1) if change == "cutoff" else CUTOFF,
        )


def test_ordinary_historical_dependency_does_not_override_identity() -> None:
    basic = {
        "data": {"name": "ordinary"},
        "_pit_context": {"safe": True, "requested_as_of_date": DAY.isoformat()},
    }
    assert fixed_historical_profile({"0_basic": basic}, symbol=SYMBOL, day=DAY) is None
