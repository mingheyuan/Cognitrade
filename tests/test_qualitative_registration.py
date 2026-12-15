"""The registered qualitative model must remain the original Pydantic model."""

from domain_packs.finance_ashare.subagents import (
    uzi_input_views,
    uzi_llm_support,
    uzi_qualitative_deep_dive,
)
from research_system.market_data import research_enrichment, research_prompt_views
from research_system.runtime import finance


def test_registered_result_class_is_used_for_both_research_schemas() -> None:
    model = uzi_qualitative_deep_dive.QualitativeGroupResult
    assert finance.qualitative.QualitativeGroupResult is model
    assert research_enrichment.ResearchSuggestionGroup.model_fields["research"].annotation is model
    assert research_enrichment.ResearchProposalGroup.model_fields["research"].annotation is model
    assert research_enrichment.validate_group is uzi_qualitative_deep_dive.validate_group


def test_evidence_views_and_model_failures_use_pack_implementations() -> None:
    assert finance.input_views is uzi_input_views
    assert finance.model_output is uzi_llm_support
    assert research_prompt_views.compact_evidence_view is uzi_input_views.compact_evidence_view
    assert research_enrichment.model_failure_record is uzi_llm_support.model_failure_record
    assert research_enrichment.parse_uzi_structured is uzi_llm_support.parse_uzi_structured
