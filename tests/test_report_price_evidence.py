"""Boundary cases for the original close, native report and frozen manifest."""
from __future__ import annotations

from collections.abc import Callable
from copy import deepcopy
from typing import Any

import pytest

from research_system.strategies.reports.price_evidence import (
    frozen_reference_price_evidence,
)
from tests.test_frozen_reference_price_evidence import fixture_input

price_inputs: Callable[[], tuple[dict[str, Any], dict[str, Any]]] = fixture_input


def test_digest_format_accepts_uppercase_but_the_frozen_binding_is_exact() -> None:
    manifest, content = price_inputs()
    item = manifest["items"][0]
    snapshot = item["snapshots"][0]
    snapshot["content_hash"] = "A" * 64
    proof = frozen_reference_price_evidence(manifest, "688012.SH", content)
    assert proof["reason"] == "frozen_reference_hash_or_binding_missing"
    assert proof["snapshot_content_hash"] == "A" * 64
    item["bundle"]["items"][0]["content_hash"] = snapshot["content_hash"]
    assert frozen_reference_price_evidence(manifest, "688012.SH", content)["status"] == "verified"


@pytest.mark.parametrize("value", [None, False, True, 0, -1, "NaN", "inf"])
def test_native_price_is_checked_before_an_absent_frozen_price(value: object) -> None:
    manifest, content = price_inputs()
    row = content["results"][0]
    row["raw"]["dimensions"]["0_basic"]["data"]["price"] = value
    snapshot = manifest["items"][0]["snapshots"][0]
    del snapshot["facts"]["_uzi_raw_result"]["data"]["price"]
    proof = frozen_reference_price_evidence(manifest, "688012", row)
    assert proof["reason"] == "native_basic_price_missing"
    assert "price" not in proof


@pytest.mark.parametrize("valid,day", [(True, 20260901), (False, "20260230"), (False, "20260903")])
def test_compact_trade_date_without_a_date_field(valid: bool, day: object) -> None:
    manifest, content = price_inputs()
    facts = manifest["items"][0]["snapshots"][0]["facts"]
    bar = facts["_market_data_audit"]["normalized_payload"]["raw"]["market_hist"]["latest_bar"]
    del bar["date"]
    bar["trade_date"] = day
    proof = frozen_reference_price_evidence(manifest, "688012", content)
    assert proof["native_anchor_price"] == 180.25
    if valid:
        assert proof["trade_date"] == "2026-09-01"
        assert "suggested_collection" not in proof
    else:
        assert proof["reason"] == "basic_price_trade_date_unproven"


def test_multiple_matching_rows_do_not_silently_choose_the_first_price() -> None:
    manifest, content = price_inputs()
    content["results"].append(deepcopy(content["results"][0]))
    assert frozen_reference_price_evidence(manifest, "688012", content)["reason"] == "native_basic_price_missing"
    manifest["items"].append(deepcopy(manifest["items"][0]))
    proof = frozen_reference_price_evidence(manifest, "688012", content)
    assert proof["reason"] == "frozen_stock_bundle_missing"
    assert "bundle_id" not in proof
