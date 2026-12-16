from __future__ import annotations

from collections.abc import Iterator
from pathlib import Path
from typing import cast
from unittest.mock import Mock, patch

import pytest

from domain_packs.finance_ashare.subagents import task_intake
from domain_packs.finance_ashare.tools.fund_master import (
    FundResolution,
    FundSecurityMaster,
)
from domain_packs.finance_ashare.tools.security_master import (
    AShareSecurityMaster,
    SecurityResolution,
)
from research_system.runtime.domain_packs import DomainPackRegistry


@pytest.fixture
def directories() -> Iterator[tuple[Mock, Mock]]:
    with (
        patch.object(task_intake, "_FUND_MASTER") as funds,
        patch.object(task_intake, "_SECURITY_MASTER") as stocks,
    ):
        funds.resolve.return_value = FundResolution(
            [], [], [], "offline", "catalog unavailable"
        )
        stocks.resolve.return_value = SecurityResolution([], [], [], "offline")
        yield funds.resolve, stocks.resolve


def test_structured_portfolio_skips_network_and_preserves_input(
    directories: tuple[Mock, Mock],
) -> None:
    funds, stocks = directories
    holdings = [{"symbol": "600001", "weight": 0.5}]
    slots = {"portfolio_name": "old"}
    decision = task_intake.resolve_request(
        {
            "user_query": "组合表现",
            "intent": "uzi_returns",
            "slots": slots,
            "constraints": {
                "portfolio_holdings": holdings,
                "portfolio_name": "new",
                "benchmark_return": 0,
            },
        }
    )
    assert decision["status"] == "accepted"
    assert decision["slots"] == {
        "portfolio_name": "new",
        "portfolio_holdings": holdings,
        "benchmark_return": 0,
    }
    assert slots == {"portfolio_name": "old"}
    assert not funds.call_args.kwargs["allow_network"]
    assert not stocks.call_args.kwargs["allow_network"]


def test_explicit_fund_codes_win_over_stock_matches(
    directories: tuple[Mock, Mock],
) -> None:
    funds, stocks = directories
    stocks.return_value = SecurityResolution(["000001", "600000"], [], [], "alias")
    decision = task_intake.resolve_request(
        {
            "user_query": "长期",
            "intent": "fund_research",
            "slots": {"fund_codes": ["000001"]},
        }
    )
    assert decision["status"] == "accepted"
    assert decision["slots"] == {
        "fund_codes": ["000001"],
        "symbols": ["600000"],
        "investment_cycle": "long_term",
    }
    assert funds.call_args.kwargs["allow_network"] is True


def test_comparison_checks_target_count_before_research_profile(
    directories: tuple[Mock, Mock],
) -> None:
    _, stocks = directories
    stocks.return_value = SecurityResolution(["600000"], [], [], "alias")
    decision = task_intake.resolve_request(
        {"user_query": "对比", "intent": "stock_compare"}
    )
    assert decision["constraints"] == {"requested_target_count": 2}
    clarification = cast(dict[str, object], decision["clarification"])
    assert clarification["missing_fields"] == ["symbols"]
    assert clarification["context"] == {
        "query": "对比",
        "intent": "stock_compare",
        "reason": "comparison_targets_missing",
        "target_scope": None,
    }


def test_continuation_uses_runtime_context(directories: tuple[Mock, Mock]) -> None:
    decision = task_intake.resolve_request(
        {
            "user_query": "继续",
            "intent": "stock_check",
            "_runtime_context": {"conversation_context": [{"role": "user"}]},
            "constraints": {"research_profile": "lite"},
        }
    )
    assert decision["constraints"] == {"continuation": True, "research_profile": "lite"}
    assert decision["status"] == "accepted"


def test_gated_prior_run_is_available_for_review(
    directories: tuple[Mock, Mock],
) -> None:
    history = [
        {"run_id": "first", "status": "completed", "intent": "review_thesis"},
        {"run_id": "second", "status": "gated", "intent": "stock_check"},
    ]
    decision = task_intake.resolve_request(
        {
            "user_query": "上一轮",
            "intent": "review_thesis",
            "_runtime_context": {"recent_runs": history},
            "constraints": {"research_profile": "deep"},
        }
    )
    assert decision["status"] == "accepted"
    assert decision["constraints"] == {
        "review_target_run_id": "second",
        "research_profile": "deep",
    }


def test_load_acceptance_through_pack_manifest(directories: tuple[Mock, Mock]) -> None:
    funds, stocks = directories
    registry = DomainPackRegistry.load(Path.cwd() / "domain_packs")
    manifest = registry.get("finance_ashare")
    assert manifest.intake.implementation
    resolver = registry.resolve_callable(
        domain_id=manifest.domain_id, implementation=manifest.intake.implementation
    )
    with (
        patch.object(FundSecurityMaster, "resolve", funds),
        patch.object(AShareSecurityMaster, "resolve", stocks),
    ):
        result = resolver({"intent": "review_thesis", "user_query": "复核"})
    assert result["clarification"]["missing_fields"] == ["review_target_run_id"]
