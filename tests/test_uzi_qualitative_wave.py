"""Offline checks for scheduling three independent qualitative groups."""

from pathlib import Path
from types import SimpleNamespace

import pytest

from domain_packs.finance_ashare.subagents import uzi_qualitative_deep_dive as research
from domain_packs.finance_ashare.subagents.uzi_input_views import UziInputBudgetExceeded
from tests.test_uzi_qualitative_deep_dive import (
    QualitativeProvider,
    build_deep_base,
    make_qualitative_rows,
)


def test_last_group_exceeds_budget_before_any_group_is_dispatched(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    provider = QualitativeProvider()
    label = research.QUALITATIVE_GROUPS[-1][0]
    checked: list[str] = []

    def check(system_prompt: str, user_prompt: str) -> None:
        first = user_prompt.splitlines()[0]
        checked.append(first)
        if label in first:
            raise UziInputBudgetExceeded("last group")

    monkeypatch.setattr(research, "check_qualitative_prompt_budget", check)
    with pytest.raises(UziInputBudgetExceeded, match="last group"):
        research.apply_qualitative_deep_dive(
            build_deep_base(),
            snapshot_rows=make_qualitative_rows(),
            llm_provider=provider,
        )
    assert len(checked) == 5
    assert not provider.system_prompts


def test_source_gap_blocks_only_its_group_and_keeps_all_prior_reasons() -> None:
    label, dimensions = research.QUALITATIVE_GROUPS[1]
    prior = [
        {"stage": f"qualitative_{label}", "kind": kind}
        for kind in ("agent_content_invalid", "source_gap")
    ]
    provider = QualitativeProvider()
    result = research.apply_qualitative_deep_dive(
        build_deep_base(),
        snapshot_rows=make_qualitative_rows(),
        llm_provider=provider,
        previous_failures=prior,
    )
    execution = result["qualitative_agent_execution"]
    assert execution["completed_group_count"] == 2
    assert len(provider.system_prompts) == 2
    assert execution["failure_records"] == prior
    assert (
        execution["errors"][0]
        == f"{label}:source_gap:collect_data:new_manifest_required"
    )
    assert all(dim not in result["qualitative_deep_dive"] for dim in dimensions)


class ArchivedProvider(QualitativeProvider):
    def __init__(self, root: Path) -> None:
        super().__init__()
        self.settings = SimpleNamespace(workspace_root=root)
        self.last_call_metadata = {"frozen_read_audit": {"read": 1}}


def test_damaged_group_only_is_recomputed_and_other_read_audits_are_restored(
    tmp_path: Path,
) -> None:
    provider = ArchivedProvider(tmp_path)
    snapshots = make_qualitative_rows()
    first = research.apply_qualitative_deep_dive(
        build_deep_base(),
        snapshot_rows=snapshots,
        llm_provider=provider,
    )
    cache = sorted(tmp_path.rglob("*.json"))
    assert len(cache) == 3
    cache[0].write_text("{", encoding="utf-8")
    events: list[dict[str, object]] = []
    second = research.apply_qualitative_deep_dive(
        build_deep_base(),
        snapshot_rows=snapshots,
        llm_provider=provider,
        progress_callback=events.append,
    )
    assert first["qualitative_deep_dive"] == second["qualitative_deep_dive"]
    assert len(provider.system_prompts) == 4
    assert [row["cache_hit"] for row in events] == [True, True, False]
    audits = second["qualitative_agent_execution"]["frozen_read_audits"]
    assert sum(audit.get("cache_hit") is True for audit in audits.values()) == 2


def test_partial_evidence_is_delivered_without_promoting_disclosures_to_citations() -> (
    None
):
    snapshots = make_qualitative_rows()
    snapshots[0]["facts"]["sources"].pop()
    result = research.apply_qualitative_deep_dive(
        build_deep_base(),
        snapshot_rows=snapshots,
        llm_provider=QualitativeProvider(disclose_missing=True),
    )
    execution = result["qualitative_agent_execution"]
    assert execution["completed_group_count"] == 3
    assert execution["status"] == "incomplete"
    assert execution["evidence_count"] == 11
    assert (
        execution["failure_records"][0]["error_type"] == "QualitativeCitationIncomplete"
    )
    row = result["qualitative_deep_dive"]["3_macro"]
    assert len(row["evidence"]) == len(row["disclosures"]) == 1
    assert row["disclosures"][0]["source"] == "unknown"
