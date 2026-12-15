from __future__ import annotations

from collections.abc import Callable
from datetime import UTC, date, datetime
from unittest.mock import Mock

import pytest

from domain_packs.finance_ashare.skills.events_snapshot.skill import EventsSnapshotSkill
from domain_packs.finance_ashare.skills.policy_snapshot.skill import PolicySnapshotSkill
from domain_packs.finance_ashare.skills.sentiment_snapshot.skill import (
    SentimentSnapshotSkill,
)
from domain_packs.finance_ashare.vendor.uzi_3_9_2 import source_priority
from research_system.adapters.vendors import uzi_policy_search
from research_system.market_data import fixed_pit_inputs
from research_system.schemas.snapshots import VerifiedSnapshot

DAY = date(2026, 11, 12)
CUTOFF = datetime(2026, 11, 12, 8, tzinfo=UTC)
SYMBOL = "600000.SH"


@pytest.mark.parametrize(
    ("skill", "dimension"),
    [
        (EventsSnapshotSkill, "15_events"),
        (PolicySnapshotSkill, "13_policy"),
        (SentimentSnapshotSkill, "17_sentiment"),
    ],
)
@pytest.mark.parametrize("source_id", ["tushare", "tushare_proxy"])
def test_historical_priority_excludes_unbound_live_inputs(
    monkeypatch: pytest.MonkeyPatch,
    skill: type[EventsSnapshotSkill | PolicySnapshotSkill | SentimentSnapshotSkill],
    dimension: str,
    source_id: str,
) -> None:
    basic = {
        "data": {"name": "bank"},
        "_pit_context": {"safe": True, "requested_as_of_date": DAY.isoformat()},
    }
    deps: dict[str, dict[str, object]] = {
        "0_basic": basic,
        "live": {"data": {"new": True}},
    }
    raw = {
        "_source": {"source_id": source_id, "provider_id": "primary"},
        "data": {"rows": [1]},
        "_pipeline": {"quality": "partial"},
        "_source_trace": [{"status": "available"}],
    }
    select = Mock(return_value=raw)
    monkeypatch.setattr(source_priority, "run_preferred_dimension", select)
    result = VerifiedSnapshot.model_validate(
        skill().run(
            query="bank",
            symbol=SYMBOL,
            as_of_date=DAY,
            cutoff_at=CUTOFF,
            dependencies=deps,
        )
    )
    assert select.call_args.args[:2] == (dimension, SYMBOL)
    assert select.call_args.kwargs["dependencies"] == {
        "0_basic": basic,
        "_tushare_cutoff_at": CUTOFF.isoformat(),
    }
    assert "_tushare_cutoff_at" not in deps
    assert result.degrade_reason == "partial_source_coverage"
    assert result.source.source_id == source_id
    assert result.facts["_uzi_raw_result"] == raw
    assert result.source_trace == raw["_source_trace"]


@pytest.mark.parametrize(
    ("safe", "day"), [(False, DAY.isoformat()), (True, "1999-12-31")]
)
def test_policy_ignores_unproved_company_identity(
    monkeypatch: pytest.MonkeyPatch, safe: bool, day: str
) -> None:
    skill = PolicySnapshotSkill()
    disclosure = Mock(return_value={"policy_signals": [1]})
    topics = Mock()
    monkeypatch.setattr(skill.adapter, "get_policy_snapshot", disclosure)
    monkeypatch.setattr(uzi_policy_search, "collect_policy_search", topics)

    def native(
        dim: str, symbol: str, read: Callable[[], dict[str, object]], **kwargs: object
    ) -> dict[str, object]:
        assert kwargs["dependencies"] == {}
        snapshot = read()
        assert snapshot["data"] == {"policy_signals": [1]}
        return {**snapshot, "_source_trace": [{"status": "checked"}]}

    monkeypatch.setattr(source_priority, "run_preferred_dimension", native)
    basic = {
        "data": {"name": "future", "industry": "banks"},
        "_pit_context": {"safe": safe, "requested_as_of_date": day},
    }
    result = skill.run(
        query="test", symbol=SYMBOL, as_of_date=DAY, dependencies={"0_basic": basic}
    )
    disclosure.assert_called_once_with(
        theme="", constituents=[{"code": "600000", "name": ""}], as_of_date=DAY
    )
    topics.assert_not_called()
    assert result["facts"]["availability"] == "available"
    assert result["source_trace"] == [{"status": "checked"}]


def test_policy_uses_one_verified_profile_across_sources(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    bound = fixed_pit_inputs.bind_pit_input(
        {"data": {"name": "bank", "industry": "banks"}},
        symbol=SYMBOL,
        dimension="0_basic",
        day=DAY,
        cutoff=CUTOFF,
        identity={"snapshot_id": "profile", "snapshot_hash": "a" * 64},
    )
    validate = Mock(wraps=fixed_pit_inputs.validate_pit_input)
    monkeypatch.setattr(fixed_pit_inputs, "validate_pit_input", validate)
    skill = PolicySnapshotSkill()
    disclosure = Mock(return_value={"policy_signals": [1]})
    topics = Mock(return_value={"data": {"query_window": {"end": DAY.isoformat()}}})
    monkeypatch.setattr(skill.adapter, "get_policy_snapshot", disclosure)
    monkeypatch.setattr(uzi_policy_search, "collect_policy_search", topics)

    def native(
        dim: str, symbol: str, read: Callable[[], dict[str, object]], **kwargs: object
    ) -> dict[str, object]:
        assert kwargs["dependencies"] == {
            "0_basic": bound,
            "_tushare_cutoff_at": CUTOFF.isoformat(),
        }
        return read()

    monkeypatch.setattr(source_priority, "run_preferred_dimension", native)
    skill.run(
        query="test",
        symbol=SYMBOL,
        as_of_date=DAY,
        cutoff_at=CUTOFF,
        dependencies={"0_basic": bound},
    )
    validate.assert_called_once()
    assert topics.call_args.kwargs["industry"] == "banks"
    disclosure.assert_called_once_with(
        theme="banks", constituents=[{"code": "600000", "name": "bank"}], as_of_date=DAY
    )
