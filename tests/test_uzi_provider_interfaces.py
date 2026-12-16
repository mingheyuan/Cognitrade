"""Validate the request controls and provider routing without a live model."""

from __future__ import annotations

from collections.abc import Callable
from pathlib import Path
from threading import Event
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from pydantic import BaseModel

from domain_packs.finance_ashare.subagents import uzi_llm_support as support
from research_system.configuration.settings import Settings
from research_system.runtime.providers.codex_provider import CodexProvider


class _Answer(BaseModel):
    value: int


def configured_provider(tmp_path: Path) -> CodexProvider:
    settings = Settings(
        workspace_root=tmp_path,
        runs_root=tmp_path,
        reports_root=tmp_path,
        memory_root=tmp_path,
        config_root=tmp_path,
        domain_packs_root=tmp_path,
        provider_policy_path=tmp_path / "policy",
        data_sources_path=tmp_path / "sources",
        mcp_servers_path=tmp_path / "mcp",
        uzi_llm_deep_request_timeout_seconds=121,
        uzi_llm_buy_zone_request_timeout_seconds=45,
        uzi_llm_max_concurrency=3,
    )
    factory: Callable[[Settings], CodexProvider] = CodexProvider
    return factory(settings)


def test_configured_budgets_and_worker_limit(tmp_path: Path) -> None:
    provider = configured_provider(tmp_path)
    assert support.resolve_uzi_llm_worker_count(provider, 9, ceiling=5) == 3
    assert (
        support.resolve_uzi_llm_request_timeout(provider, research_profile=" deep ")
        == 121
    )
    assert (
        support.resolve_uzi_llm_request_timeout(
            provider, research_profile="deep", uzi_stage="buy_zone_growth"
        )
        == 45
    )
    assert (
        support.resolve_uzi_llm_request_timeout(
            provider, research_profile="deep", uzi_stage="narrative_core"
        )
        == 121
    )


def test_builtin_parser_receives_the_original_cancellation_and_deadline(
    tmp_path: Path,
) -> None:
    provider = configured_provider(tmp_path)
    cancelled = Event()
    with (
        patch.object(support, "monotonic", return_value=100),
        patch.object(provider, "_execute", return_value='{"value":2}') as execute,
    ):
        result = support.parse_uzi_structured(
            provider,
            system_prompt="offline",
            user_prompt="example",
            schema=_Answer,
            deadline_at=133,
            cancellation=cancelled,
            research_profile="deep",
        )
    assert result == _Answer(value=2)
    assert execute.call_count == 1
    assert execute.call_args.kwargs["deadline_at"] == 133
    assert execute.call_args.kwargs["cancellation"] is cancelled


def test_nested_control_inherits_the_earliest_expiry() -> None:
    calls: list[str] = []

    def parse(*, user_prompt: str) -> str:
        calls.append(user_prompt)
        return user_prompt

    wrapped = support.with_uzi_request_control(
        SimpleNamespace(parse=parse), deadline_at=100
    )
    outer = support.with_uzi_request_control(wrapped, deadline_at=120)
    with (
        patch.object(support, "monotonic", return_value=110),
        pytest.raises(support.UziRequestDeadline),
    ):
        support.parse_uzi_structured(outer, user_prompt="expired")
    assert not calls


def test_external_provider_can_supply_controls_after_construction() -> None:
    class Provider:
        def parse(self, *, user_prompt: str) -> str:
            return user_prompt

    provider = Provider()
    assert (
        support.parse_uzi_structured(
            provider, user_prompt="one", reasoning_effort="high"
        )
        == "one"
    )
    cancelled = Event()
    cancelled.set()
    with (
        patch.object(provider, "_uzi_cancellation", cancelled, create=True),
        pytest.raises(support.UziRequestCancelled),
    ):
        support.parse_uzi_structured(provider, user_prompt="two")
