"""Snapshot admission, typed views and the published registry are separate contracts."""

from __future__ import annotations

from copy import deepcopy
from datetime import UTC, date, datetime

import pytest
from pydantic import ValidationError

from research_system.contracts import (
    BasicSnapshot,
    CapitalFlowSnapshot,
    FinancialsSnapshot,
    FuturesSnapshot,
    KlineSnapshot,
    ValuationSnapshot,
)
from research_system.market_data import (
    SnapshotIngestInput,
    SnapshotStatus,
    get_dimension_contract,
    registry,
)


def test_basic_identity_uses_the_retained_native_root_without_editing_it() -> None:
    payload = {
        "raw": {"name": "公告更正", "price": 0, "industry": "制造"},
        "_uzi_raw_result": {"data": {"name": "原始名称", "price": 12.5}},
    }
    before = deepcopy(payload)
    view = get_dimension_contract("0_basic").read(payload)
    assert isinstance(view, BasicSnapshot)
    assert (view.name, view.price, view.industry, view.pb) == ("公告更正", 0, "制造", None)
    assert before == payload


def test_financials_use_envelope_when_the_raw_record_is_empty() -> None:
    view = get_dimension_contract("1_financials").read(
        {"raw": {}, "_uzi_raw_result": {"data": {"roe": "8.5%", "roe_history": [0, None]}}}
    )
    assert isinstance(view, FinancialsSnapshot)
    assert view.roe == "8.5%"
    assert view.roe_history == [0, None]
    assert view.net_margin is None


def test_valuation_preserves_zero_missing_and_evidence_labels() -> None:
    view = get_dimension_contract("10_valuation").read({"pe": 0, "pb": "证据不足"})
    assert isinstance(view, ValuationSnapshot)
    assert view.pe == 0 and view.pb == "证据不足" and view.industry_pe is None
    with pytest.raises(ValidationError) as malformed:
        get_dimension_contract("10_valuation").read({"pe": {"invalid": 1}})
    assert malformed.value.errors()[0]["loc"][0] == "pe"


@pytest.mark.parametrize("northbound", [{"history": []}, [{"date": "2026-11-12"}]])
def test_capital_flow_history_keeps_both_stored_shapes(northbound: object) -> None:
    view = get_dimension_contract("12_capital_flow").read({"raw": {"northbound": northbound}})
    assert isinstance(view, CapitalFlowSnapshot)
    assert view.northbound == northbound
    assert view.margin_recent is None


def test_futures_mapping_and_price_trend_remain_distinct() -> None:
    view = get_dimension_contract("9_futures").read(
        {"raw": {"linked_contract": "cu", "contract_mapping": {"market": "SHFE"}, "contract_trend": 0.5}}
    )
    assert isinstance(view, FuturesSnapshot)
    assert view.linked_contract == "cu" and view.contract_mapping == {"market": "SHFE"}
    assert view.contract_trend == 0.5 and view.price_trend is None


def test_raw_bars_are_not_substituted_for_execution_prices() -> None:
    contract = get_dimension_contract("2_kline")
    bars = [{"close": 10.0}]
    view = contract.read({"ohlcv": [], "raw": {"ohlcv": bars, "ohlcv_adjustment": "raw"}})
    assert isinstance(view, KlineSnapshot)
    assert view.has_bars and view.raw_ohlcv == bars
    assert not list(view.execution_rows)
    assert view.uses_unadjusted_prices(None)
    assert not view.uses_unadjusted_prices("forward")
    view = contract.read({"ohlcv": bars})
    assert isinstance(view, KlineSnapshot)
    assert list(view.execution_rows) == bars
    assert not view.uses_unadjusted_prices(None)
    assert view.uses_unadjusted_prices("NONE")


def test_admission_rules_are_not_added_to_published_contracts() -> None:
    assert get_dimension_contract("0_basic").hard_requirements == ("native_required_fields",)
    assert get_dimension_contract("2_kline").hard_requirements == ("nonempty_ohlcv",)
    for public in registry.contract_payload()["dimensions"]:
        assert "audit_requirements" not in public
        assert "hard_requirements" not in public


@pytest.mark.parametrize("native", [True, False])
def test_only_native_gate_separates_hard_requirements_from_audit(native: bool) -> None:
    contract = get_dimension_contract("0_basic")
    now = datetime(2026, 11, 12, 7, tzinfo=UTC)
    item = SnapshotIngestInput(
        dimension=contract.dimension, symbol="600519.SH", market="CN_EQUITY", exchange_timezone="Asia/Shanghai",
        as_of_date=date(2026, 11, 12), published_at=now, effective_at=now, observed_at=now,
        status=SnapshotStatus.AVAILABLE, payload={"raw": {"price": 12.5}},
        validation={"adapter": "cognitrade_uzi_native_gate_v1"} if native else {},
    )
    fields = ["native required fields missing: name"]
    result = contract.validation_result(item, {"provenance": ["no evidence"], "payload": fields})
    assert result.audit_errors == ["no evidence", *fields]
    expected = fields if native else result.audit_errors
    assert contract.hard_errors(result) == expected
