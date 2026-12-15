"""Separate direct calls to the built-in fund skill from injected loaders and equity proxies."""

from datetime import UTC, datetime
from threading import Event, RLock
from types import SimpleNamespace
from unittest.mock import Mock, patch

import pytest

from research_system.market_data import fund_collection_interfaces
from research_system.market_data.fund_collection_interfaces import (
    archive_enabled,
    child_cancellation,
    current_loader,
    historical_loader,
    load_external_holdings,
    resume_external_children,
)
from research_system.market_data.fund_collection_jobs import FundExpansionFailure
from research_system.market_data.fund_holding_collection import (
    FundHoldingCollectionCoordinator,
)
from research_system.persistence.database import StrategyDatabase
from research_system.runtime.domain_packs.finance import finance


def test_default_skill_receives_cancellation_only_for_historical_holdings() -> None:
    now = datetime(2025, 4, 8, 2, tzinfo=UTC)
    db = StrategyDatabase("sqlite:///:memory:")
    db.create_schema()
    coordinator = FundHoldingCollectionCoordinator(db, clock=lambda: now)
    try:
        job = coordinator.create_job(
            tenant_id="t",
            user_id="u",
            actor_id="u",
            fund_code="020464",
            as_of_date=now.date(),
            submit=False,
        )
        claim = coordinator.leases.claim_parent(
            job["id"], RLock(), coordinator.equity_collection
        )
        assert claim is not None
        cancellation = Event()
        skill = finance.fund_snapshots.FundSnapshotSkill
        with (
            patch.object(
                skill, "run", autospec=True, return_value={"source": "live"}
            ) as live,
            patch.object(
                skill,
                "run_holdings_as_of",
                autospec=True,
                return_value={"source": "pit"},
            ) as historical,
            patch.object(
                fund_collection_interfaces, "signature", side_effect=AssertionError
            ),
        ):
            assert coordinator.snapshots.load_current(
                claim, cancellation=cancellation
            ) == {"source": "live"}
            assert coordinator.snapshots.load_historical(
                claim, cancellation=cancellation
            ) == {"source": "pit"}
        assert live.call_count == historical.call_count == 1
        assert live.call_args.kwargs == {
            "query": "显式采集基金 020464 前十大持仓",
            "fund_codes": ["020464"],
            "fund_category": None,
            "candidate_pool_size": 1,
            "investment_cycle": "long_term",
        }
        assert historical.call_args.kwargs == {
            "query": "重建基金 020464 在 2025-04-08 可见的前十大持仓",
            "fund_code": "020464",
            "as_of_date": now.date(),
            "investment_cycle": "long_term",
            "cancellation": cancellation,
        }
    finally:
        coordinator.close()
        db.close()


def test_external_function_without_cancellation_keeps_its_call_shape() -> None:
    def fetch(*, query: str) -> dict[str, str]:
        return {"query": query}

    assert load_external_holdings(
        current_loader(fetch), Event(), "invalid", query="fund"
    ) == {"query": "fund"}
    with pytest.raises(FundExpansionFailure) as failure:
        historical_loader(fetch)
    assert failure.value.provider_status == "pit_not_supported"
    assert not failure.value.retryable


def test_external_method_can_receive_cancellation_and_must_return_a_mapping() -> None:
    signal = Event()
    fetch = Mock(return_value=None)
    loader = SimpleNamespace(run_holdings_as_of=fetch)
    with pytest.raises(TypeError, match="must return a mapping"):
        load_external_holdings(
            historical_loader(loader), signal, "must return a mapping", query="past"
        )
    fetch.assert_called_once_with(query="past", cancellation=signal)


def test_proxy_precedes_delegate_and_receives_unique_ids_in_first_seen_order() -> None:
    delegate = SimpleNamespace(resume_agent_recovery_jobs=Mock(return_value=2))
    proxy = SimpleNamespace(
        delegate=delegate, resume_agent_recovery_jobs=Mock(return_value=None)
    )
    assert resume_external_children(proxy, ["b", "a", "b"]) == 0
    proxy.resume_agent_recovery_jobs.assert_called_once_with(["b", "a"])
    delegate.resume_agent_recovery_jobs.assert_not_called()
    proxy.resume_agent_recovery_jobs = None
    assert resume_external_children(proxy, ["b", "a", "b"]) == 2
    delegate.resume_agent_recovery_jobs.assert_called_once_with(["b", "a"])
    assert child_cancellation(proxy) is None
    assert not archive_enabled(proxy)
