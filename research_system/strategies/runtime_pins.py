"""Resolve publication identities for strategy documents."""

from __future__ import annotations

from typing import TYPE_CHECKING

from research_system.market_data.runtime_pins import (
    BEHAVIOR_VERSION,
    PROJECTION_VERSION,
    REPLAY_POLICY,
    UZI_REPORT_VERSION,
    UZI_SOURCE_COMMIT,
    PublicationModel,
    canonical_hash,
    deployed_prompt_hash,
    deployed_workflow_pins,
    execution_identity,
    finance,
    prompt_contract,
)

if TYPE_CHECKING:
    from research_system.strategies.contracts import StrategyDocument

__all__ = [
    "BEHAVIOR_VERSION",
    "PROJECTION_VERSION",
    "REPLAY_POLICY",
    "UZI_REPORT_VERSION",
    "UZI_SOURCE_COMMIT",
    "PublicationModel",
    "canonical_hash",
    "deployed_prompt_hash",
    "deployed_workflow_pins",
    "execution_identity",
    "finance",
    "prompt_contract",
    "resolve_publication_document",
]


def resolve_publication_document(
    document: StrategyDocument, settings: object = None
) -> StrategyDocument:
    from research_system.strategies.contracts import is_report_conditions

    if not is_report_conditions(document):
        return document  # Historical V1 serialization/hash remains untouched.
    runtime = deployed_workflow_pins(settings)
    resolved = document.model_copy(deep=True)
    resolved.pins = resolved.pins.model_copy(
        update={
            "uzi_source_commit": runtime["workflow_commit"],
            "uzi_methodology_version": runtime["skill_version"],
            "model_id": runtime["model_id"],
            "model_parameters": runtime["model_parameters"],
            "prompt_hash": runtime["prompt_hash"],
        }
    )
    return resolved
