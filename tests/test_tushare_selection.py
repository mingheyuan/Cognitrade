"""Whole-observation priorities for the domestic and foreign source chains."""

from datetime import date

from research_system.adapters.tushare.selection import PreferredObservations, Row

_TARGET = date(2026, 9, 24)


def _merge(selected: PreferredObservations, fields: Row, source: str) -> None:
    data, provenance = selected.prepare(fields)
    selected.merge(data, provenance, source, f"{source}_fixture")


def test_inventory_replaces_the_other_sources_incomplete_receipt() -> None:
    selected = PreferredObservations("9_futures", _TARGET, False, False)
    _merge(
        selected,
        {
            "price_trend": "up",
            "inventory_detail": {"unit": "tons"},
            "inventory_status": "partial",
        },
        "first",
    )
    _merge(
        selected,
        {"inventory": 13, "inventory_detail": {"quantity": 13, "unit": "lots"}},
        "second",
    )
    assert selected.primary == "first"
    assert selected.facts["inventory_detail"] == {"quantity": 13, "unit": "lots"}
    assert "inventory_status" not in selected.facts
    assert selected.sources == {
        "price_trend": "first_fixture",
        "inventory": "second_fixture",
        "inventory_detail.quantity": "second_fixture",
        "inventory_detail.unit": "second_fixture",
    }


def test_disclosure_pair_keeps_authoritative_empty_and_replaces_partial_pledge() -> (
    None
):
    selected = PreferredObservations("11_governance", _TARGET, False, True)
    _merge(
        selected,
        {
            "controller_pledge_coverage": {"status": "missing"},
            "actual_controller": "A",
            "insider_trades_coverage": {"query_status": "success"},
            "insider_trades_1y": [],
        },
        "first",
    )
    _merge(
        selected,
        {
            "pledge": {"ratio": 0.15},
            "actual_controller": "B",
            "insider_trades_1y": [{"change_vol": 3}],
        },
        "second",
    )
    assert selected.facts["insider_trades_1y"] == []
    assert selected.facts["actual_controller"] == "B"
    assert "controller_pledge_coverage" not in selected.facts
    assert "controller_pledge_coverage.status" not in selected.sources
    assert selected.sources["actual_controller"] == "second_fixture"


def test_second_verified_empty_window_cannot_replace_observed_events() -> None:
    selected = PreferredObservations("16_lhb", _TARGET, False, False)
    _merge(
        selected,
        {"observation_status": "verified_non_empty", "records": [{"rank": 1}]},
        "first",
    )
    assert not selected.accept_empty(
        {"observation_status": "verified_empty"}, "second", "second_fixture"
    )
    assert selected.facts["records"] == [{"rank": 1}]
    assert selected.primary == "first"


def test_materials_keep_provider_evidence_ahead_of_derived_defaults() -> None:
    selected = PreferredObservations("8_materials", _TARGET, False, False)
    _merge(
        selected,
        {
            "price_trend": "up",
            "price_trend_details": {"cost": 3},
            "_field_provenance": {"price_trend": {"origin": "direct"}},
        },
        "source",
    )
    assert selected.sources["price_trend"] == {
        "provider": "source_fixture",
        "origin": "direct",
    }
    assert selected.sources["price_trend_details.cost"] == {
        "provider": "source_fixture",
        "origin": "derived",
        "method": "arithmetic_mean",
        "source_interface": "fut_daily",
        "source_fields": ["materials_detail[].trend_pct_12m"],
    }
