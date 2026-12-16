from __future__ import annotations

import json
from copy import deepcopy
from threading import Event
from types import SimpleNamespace
from typing import cast
from unittest.mock import patch

import pytest

from domain_packs.finance_ashare.subagents import uzi_agent_roleplay as roleplay


def reference_panel() -> dict[str, object]:
    return {
        "profile": "deep",
        "evaluated_rule_count": 2,
        "votes": [
            {
                "investor_id": "buffett",
                "school": "A",
                "signal": "skip",
                "score": -1,
                "skip_reason": "missing pricing",
                "abstention_category": "missing_data",
                "required_evidence": ["price"],
            },
            {
                "investor_id": "lynch",
                "school": "B",
                "signal": "neutral",
                "score": 45,
                "confidence": 0.8,
            },
        ],
        "data_gap": ["other", "agent_roleplay_required"],
    }


def reviewed_group() -> roleplay.AgentRoleplayBatch:
    return roleplay.AgentRoleplayBatch(
        agent_reviewed=True,
        group_label="A+B · 经典价值与成长",
        votes=[
            roleplay.AgentRoleplayVote(
                investor_id="buffett",
                signal="skip",
                headline="unknown",
                reasoning="missing",
                override_rule_engine=False,
            ),
            roleplay.AgentRoleplayVote(
                investor_id="lynch",
                signal="bullish",
                score=70,
                headline="observed",
                reasoning="verified",
                override_rule_engine=True,
                override_reason="revision",
            ),
        ],
    )


def test_skip_retains_original_required_evidence_with_independent_input() -> None:
    panel = reference_panel()
    before = deepcopy(panel)
    with patch.object(roleplay, "parse_uzi_structured", return_value=reviewed_group()):
        result = roleplay.apply_deep_agent_roleplay(
            panel, features={}, llm_provider=SimpleNamespace()
        )
    assert panel == before
    first, second = cast(list[dict[str, object]], result["votes"])
    assert first["score"] is None
    assert first["required_evidence"] == ["price"]
    assert first["skip_reason"] == "missing pricing"
    assert first["abstention_category"] == "missing_data"
    assert second["original_rule_score"] == 45
    assert second["original_rule_signal"] == "neutral"
    assert result["average_score"] == 70
    assert result["confidence"] == 0.8
    assert result["data_gap"] == ["other"]


def test_exhausted_group_is_reported_without_a_new_request() -> None:
    failure = {"stage": "roleplay_A+B · 经典价值与成长", "kind": "llm_queue_timeout"}
    events: list[dict[str, object]] = []
    with patch.object(roleplay, "parse_uzi_structured") as parse:
        result = roleplay.apply_deep_agent_roleplay(
            reference_panel(),
            features={},
            llm_provider=SimpleNamespace(),
            previous_failures=[failure],
            progress_callback=events.append,
        )
    parse.assert_not_called()
    assert result["per_investor_override"] == {}
    status = cast(dict[str, object], result["roleplay"])
    assert status["failure_records"] == [failure]
    assert status["status"] == "incomplete"
    assert len(events) == 1
    assert events[0]["completed_stages"] == 0
    assert events[0]["stage_phase"] == "failed"


def test_partial_result_does_not_apply_any_votes() -> None:
    batch = reviewed_group()
    batch.votes.pop()
    before = reference_panel()
    with patch.object(roleplay, "parse_uzi_structured", return_value=batch):
        result = roleplay.apply_deep_agent_roleplay(
            before, features={}, llm_provider=SimpleNamespace()
        )
    assert result["votes"] == before["votes"]
    assert result["per_investor_override"] == {}
    assert result["quality_status"] == "data_gap"
    assert cast(dict[str, object], result["roleplay"])["completed_group_count"] == 0


def test_assignment_is_included_once_and_repair_preserves_previous_failure() -> None:
    prior = {
        "stage": "roleplay_A+B · 经典价值与成长",
        "kind": "agent_content_invalid",
        "validation_fields": ["votes.0.headline"],
    }
    with patch.object(
        roleplay, "parse_uzi_structured", return_value=reviewed_group()
    ) as parse:
        roleplay.apply_deep_agent_roleplay(
            reference_panel(),
            features={},
            llm_provider=SimpleNamespace(),
            previous_failures=[prior],
        )
    parse.assert_called_once()
    prompt = parse.call_args.kwargs["user_prompt"]
    assert json.dumps(prior, ensure_ascii=False) in prompt
    assert prompt.count("ROLEPLAY_ASSIGNMENT=") == 1
    assert '"required_investor_ids":["buffett","lynch"]' in prompt


def test_cancelled_batch_is_not_counted_as_completed() -> None:
    cancellation = Event()
    cancellation.set()
    events: list[dict[str, object]] = []
    with (
        patch.object(roleplay, "parse_uzi_structured", return_value=reviewed_group()),
        pytest.raises(RuntimeError, match="deep_agent_roleplay_cancelled"),
    ):
        roleplay.apply_deep_agent_roleplay(
            reference_panel(),
            features={},
            llm_provider=SimpleNamespace(),
            cancellation=cancellation,
            progress_callback=events.append,
        )
    assert events == []
