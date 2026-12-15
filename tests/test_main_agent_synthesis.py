"""Synthesis prompt projection and parsing at the Main Agent boundary."""

import json
from copy import deepcopy
from unittest.mock import Mock

import pytest

from research_system.runtime.core.main_agent import MainAgent


def _agent(provider: Mock) -> MainAgent:
    return MainAgent(
        settings=Mock(), run_store=Mock(), memory_store=Mock(), llm_provider=provider
    )


def _prompt(
    report: dict[str, object], artifacts: list[dict[str, object]]
) -> dict[str, object]:
    original = deepcopy((report, artifacts))
    provider = Mock(available=True)
    provider.complete.return_value = '{"conclusion":"fixture"}'
    _agent(provider).compose_research_synthesis(
        request="研究",
        report=report,
        artifacts=artifacts,
    )
    assert original == (report, artifacts)
    provider.complete.assert_called_once()
    text = provider.complete.call_args.kwargs["user_prompt"]
    body: dict[str, object] = json.loads(text.split("结构化研究事实：", 1)[1])
    return body


def test_synthesis_preserves_ranked_slots_zeroes_and_omission_counts() -> None:
    rows = [
        {"score": 0, "symbol": "股" * 260, "status": False, "unused": i}
        for i in range(16)
    ]
    facts = _prompt(
        {"evidence": rows, "assessment": {"factors": rows, "failed": rows}}, []
    )
    short = {"status": False, "symbol": "股" * 200}
    assert facts["report"] == {
        "evidence": [short] * 12 + [{"omitted_evidence_count": 4}],
        "assessment": {
            "factors": [{"symbol": "股" * 250, "score": 0, "status": False}] * 15
            + [{"omitted_factors_count": 1}],
            "failed": [short] * 15 + [{"omitted_failed_count": 1}],
        },
    }


def test_last_native_analysis_supplies_portfolio_but_both_analyses_remain() -> None:
    def analysis(symbol: str) -> dict[str, object]:
        return {
            "artifact_type": "uzi_native_analysis",
            "artifact_id": symbol,
            "content": {
                "results": [
                    {
                        "raw": {
                            "ticker": symbol,
                            "dimensions": {
                                "0_basic": {
                                    "data": {"name": "原名", "industry": "行业"}
                                }
                            },
                        },
                        "self_review": {"critical_count": 0},
                        "synthesis": {
                            "name": "简称",
                            "overall_score": 0,
                            "verdict_detail": "事实",
                        },
                    }
                ]
            },
        }

    facts = _prompt(
        {}, [analysis("one"), {"artifact_type": "snapshot"}, analysis("two")]
    )
    assert facts["portfolio_constituent_results"] == [
        {
            "symbol": "two",
            "name": "简称",
            "industry": "行业",
            "report_allowed": None,
            "quality_status": None,
            "critical_count": 0,
            "overall_score": 0,
            "verdict_label": None,
            "verdict_detail": "事实",
        }
    ]
    records = facts["active_board_artifacts"]
    assert isinstance(records, list)
    assert [record["artifact_id"] for record in records] == ["one", "two"]
    assert records[1]["content"]["results"] == facts["portfolio_constituent_results"]


def test_first_decodable_object_after_model_commentary_wins() -> None:
    provider = Mock(available=True)
    provider.complete.return_value = '注 {bad {"conclusion":" 结论 ", "follow_up":["", " 研究 "]} {"conclusion":"次条"}'
    answer = _agent(provider).compose_research_synthesis(request="问题", report={})
    assert answer == {
        "conclusion": "结论",
        "assistant_message": "结论",
        "follow_up": ["研究"],
    }


@pytest.mark.parametrize(
    ("reply", "reason"),
    [
        ("{invalid", "research_synthesis_invalid_json"),
        ("{}", "research_synthesis_missing_required_fields"),
    ],
)
def test_synthesis_strict_and_optional_error_paths(reply: str, reason: str) -> None:
    provider = Mock(available=True)
    provider.complete.return_value = reply
    agent = _agent(provider)
    assert agent.compose_research_synthesis(request="问题", report={}) is None
    with pytest.raises(ValueError, match=reason):
        agent.compose_research_synthesis(request="问题", report={}, raise_on_error=True)
