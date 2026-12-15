"""Identity-bound transport for DB-validated historical dependency snapshots.

The producer must first validate the snapshot, its immutable hash and PIT
evidence. This receipt is a transport checksum, not independent proof that an
arbitrary caller's data was historically observable.
"""

from __future__ import annotations

import re
from collections.abc import Mapping
from copy import deepcopy
from datetime import date, datetime
from typing import Any, Literal, TypedDict
from zoneinfo import ZoneInfo

from research_system.market_data.contracts import canonical_hash

VERSION = "fixed-profile-pit-input-v1"


class FixedPitReceipt(TypedDict):
    version: str
    safe: Literal[True]
    symbol: str
    dimension: str
    requested_as_of_date: str
    cutoff_at: str
    snapshot_id: str
    snapshot_hash: str
    native_result_hash: str
    industry_basis: str | None
    classification_system: str | None


def bind_pit_input(
    raw: dict[str, object],
    *,
    symbol: str,
    dimension: str,
    day: date,
    cutoff: datetime,
    identity: Mapping[str, str],
    industry_basis: str | None = None,
    classification_system: str | None = None,
) -> dict[str, object]:
    value = deepcopy(raw)
    value.pop("_pit_context", None)
    receipt = FixedPitReceipt(
        version=VERSION,
        safe=True,
        symbol=symbol,
        dimension=dimension,
        requested_as_of_date=day.isoformat(),
        cutoff_at=cutoff.isoformat(),
        snapshot_id=identity["snapshot_id"],
        snapshot_hash=identity["snapshot_hash"],
        native_result_hash=canonical_hash(value),
        industry_basis=industry_basis,
        classification_system=classification_system,
    )
    value["_pit_context"] = receipt
    return value


def validate_pit_input(
    raw: Mapping[str, object],
    *,
    symbol: str,
    dimension: str,
    day: date,
    cutoff: datetime,
) -> dict[str, object]:
    proof = raw.get("_pit_context")
    if not (
        isinstance(proof, dict)
        and proof.get("version") == VERSION
        and proof.get("safe") is True
        and proof.get("symbol") == symbol
        and proof.get("dimension") == dimension
        and proof.get("requested_as_of_date") == day.isoformat()
        and isinstance(proof.get("snapshot_id"), str)
        and proof["snapshot_id"]
        and isinstance(proof.get("snapshot_hash"), str)
        and re.fullmatch(r"[0-9a-f]{64}", proof["snapshot_hash"])
    ):
        raise ValueError("fixed_pit_binding_invalid")
    try:
        actual_cutoff = datetime.fromisoformat(proof["cutoff_at"])
        valid = (
            cutoff.tzinfo is not None
            and cutoff.utcoffset() is not None
            and actual_cutoff.tzinfo is not None
            and actual_cutoff == cutoff
            and cutoff.astimezone(ZoneInfo("Asia/Shanghai")).date() == day
            and proof.get("native_result_hash")
            == canonical_hash(
                {key: value for key, value in raw.items() if key != "_pit_context"}
            )
        )
    except (KeyError, TypeError, ValueError):
        raise ValueError("fixed_pit_binding_invalid") from None
    if not valid:
        raise ValueError("fixed_pit_binding_invalid")
    return deepcopy(proof)


def fixed_historical_profile(
    dependencies: Mapping[str, Mapping[str, Any]] | None,
    *,
    symbol: str | None,
    day: date | None,
    cutoff: datetime | None = None,
) -> Mapping[str, Any] | None:
    """Return a bound A-share input, leaving ordinary dependencies to their consumer."""
    raw = dependencies.get("0_basic") if dependencies else None
    if not raw:
        return None
    proof = raw.get("_pit_context")
    if day is None or not proof or proof.get("version") != VERSION:
        return None
    from research_system.adapters.vendors.market_router import MarketRouter

    # Match normalized tickers without rewriting the immutable receipt.
    router = MarketRouter()
    target = router.classify(symbol=str(proof.get("symbol") or ""))
    actual = router.classify(symbol=symbol)
    if (target.market, target.normalized_symbol) != (
        actual.market,
        actual.normalized_symbol,
    ):
        raise ValueError("fixed_pit_binding_symbol_mismatch")
    try:
        cutoff = cutoff or datetime.fromisoformat(proof["cutoff_at"])
    except (KeyError, TypeError, ValueError):
        raise ValueError("fixed_pit_binding_invalid") from None
    validate_pit_input(
        raw, symbol=proof["symbol"], dimension="0_basic", day=day, cutoff=cutoff
    )
    return deepcopy(raw)
