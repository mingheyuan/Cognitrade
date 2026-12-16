from __future__ import annotations

from collections import UserDict
from datetime import date
from decimal import Decimal
from enum import IntEnum
from types import MappingProxyType

import pytest

from domain_packs.finance_ashare.holding_reports import freeze_fund_holdings
from domain_packs.finance_ashare.tools.snapshots.quality import normalize_json_value
from research_system.common.records import (
    iter_record_items,
    iter_records,
    parse_mapping,
    parse_records,
    parse_section,
)
from research_system.contracts.native_fields import (
    native_allowed_empty_fields,
    native_field_quality,
)


def test_dictionary_feed_preserves_duplicates_and_excludes_general_mappings() -> None:
    item = {"symbol": "000001"}
    rows = [UserDict(item), item, None, MappingProxyType(item), item]
    assert list(iter_record_items(enumerate(rows, 1))) == [(2, item), (5, item)]
    assert list(iter_records(rows)) == [item, item]
    parsed = parse_records(iter(rows))
    assert len(parsed) == 2
    assert parsed[0] is parsed[1] is item
    assert parse_mapping(item) is item
    assert parse_mapping(UserDict(item)) == {}


def test_optional_section_keeps_nonempty_payloads_for_the_reader() -> None:
    section = MappingProxyType({"value": 0})
    assert parse_section(section) is section
    assert parse_section(None) == {}
    with pytest.raises(AttributeError, match="has no attribute 'get'"):
        parse_section("bad").get("field")


def test_disclosed_rank_uses_source_positions_before_renumbering() -> None:
    fund = {
        "fund_code": "020464",
        "fund_name": "示例股票基金",
        "holdings_period": "2026-09-30",
        "top_holdings": [
            None,
            {"code": "000001", "weight_pct": 0},
            {"code": "600519", "rank": 1},
        ],
    }
    source = {"artifact_type": "fund_snapshot", "content": {"funds": [None, fund]}}
    result = freeze_fund_holdings([source], fund_code="020464", now=date(2026, 10, 20))
    holdings = result["holdings"]
    assert isinstance(holdings, list)
    assert [(r["rank"], r["symbol"]) for r in holdings] == [
        (1, "600519"),
        (2, "000001"),
    ]
    assert holdings[1]["fund_weight_pct"] == 0


def test_normalization_keeps_numeric_enum_priority_and_decimal_policy() -> None:
    class Flag(IntEnum):
        VERIFIED = 1

    result = normalize_json_value(
        {"k": [Flag.VERIFIED, Decimal("NaN"), Decimal("1.25"), date(2025, 4, 2)]}
    )
    assert result["k"][0] is Flag.VERIFIED
    assert result["k"][1:] == [None, 1.25, "2025-04-02"]


def test_coverage_proof_and_quality_agree_only_for_verified_absence() -> None:
    proof = {
        "policy": "executive_holder_type_g_v1",
        "query_status": "success",
        "filter": "holder_type == 'G'",
        "executive_trades_count": 0,
    }
    evidence: object
    for evidence in (None, [], {}, proof):
        raw: dict[str, object] = {"insider_trades_coverage": evidence, "insider_trades_1y": []}
        payload = {"raw": {}, "_uzi_raw_result": {"data": raw}}
        result = native_field_quality("11_governance", payload)
        assert result["native_prefix"] == "_uzi_raw_result.data."
        assert (
            result["data_gaps"]
            == result["missing_required"] + result["missing_optional"]
        )
        assert result["allowed_empty_fields"] == native_allowed_empty_fields(
            "11_governance", payload
        )
        assert ("insider_trades_1y" in result["allowed_empty_fields"]) is (
            evidence is proof
        )
