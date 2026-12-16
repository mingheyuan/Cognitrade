from __future__ import annotations

from copy import deepcopy

from domain_packs.finance_ashare.subagents.uzi_392_native_methods import build_uzi_raw


def test_recovery_only_replaces_missing_observations_and_preserves_trace_order() -> (
    None
):
    raw = {"data": {"price": 0, "ratio": "N/A", "risk": False}}
    row = {
        "snapshot_type": "market",
        "symbol": "600000",
        "source_trace": ["first"],
        "source_refs": ["last"],
        "facts": {
            "_uzi_raw_result": raw,
            "price": 12,
            "ratio": 0,
            "risk": True,
            "market_overview": "view",
            "_uzi_source_trace": ["second"],
            "sector": "bank",
            "fund_managers": [],
        },
    }
    original = deepcopy(row)
    built = build_uzi_raw([row], "600000.SH")
    assert built["dimensions"] == {
        "0_basic": {
            "data": {"price": 0, "ratio": 0, "risk": False, "sector": "bank"},
            "recovery": {
                "field_policy": "fill_missing_only",
                "fields": ["ratio", "sector"],
                "source_trace": ["first"],
            },
        }
    }
    assert row == original


def test_earliest_transported_presence_keeps_explicit_nulls() -> None:
    rows = [
        {
            "symbol": "600000",
            "snapshot_type": "market",
            "facts": {
                "_uzi_root_fields": {
                    "ticker": {"present": True, "value": value},
                    "market": {"present": False, "value": "A"},
                }
            },
        }
        for value in (None, "600000")
    ]
    output = build_uzi_raw(rows, "600000")
    assert output == {"ticker": None, "dimensions": {}}


def test_excluded_row_without_native_data_retains_degradation() -> None:
    row = {
        "snapshot_type": "fundamental",
        "symbol": "600000",
        "facts": {},
        "scoring_policy": {
            "excluded": True,
            "reason": "late disclosure",
            "reason_code": "late",
        },
    }
    assert build_uzi_raw([row], "600000")["dimensions"] == {
        "1_financials": {
            "data": {},
            "error": "late",
            "_excluded_from_scoring": True,
            "_degradation": {
                "excluded_from_scoring": True,
                "reason_code": "late",
                "message": "late disclosure",
            },
        }
    }


def test_different_symbols_do_not_leak_bonus_or_root_metadata() -> None:
    other = {
        "symbol": "000001.SZ",
        "snapshot_type": "similar_stocks",
        "facts": {
            "_uzi_root_fields": {"ticker": {"present": True, "value": "other"}},
            "_uzi_raw_result": {"data": {"similar_stocks": ["unrelated"]}},
        },
    }
    assert build_uzi_raw([other], "600000") == {
        "ticker": "600000",
        "market": "A",
        "full": "600000.SH",
        "code": "600000",
        "dimensions": {},
    }
