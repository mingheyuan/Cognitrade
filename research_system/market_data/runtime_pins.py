"""Resolve publication identities from the deployed model behavior contract."""

from __future__ import annotations

from functools import lru_cache
from typing import TypedDict

from pydantic import BaseModel, ConfigDict

from research_system.market_data.contracts import canonical_hash
from research_system.market_data.native_projection import PROJECTION_VERSION
from research_system.market_data.quant_auxiliary import REPLAY_POLICY
from research_system.runtime.domain_packs.finance import finance
from research_system.runtime.providers.codex_transport import execution_identity

__all__ = [
    "BEHAVIOR_VERSION",
    "PROJECTION_VERSION",
    "REPLAY_POLICY",
    "UZI_REPORT_VERSION",
    "UZI_SOURCE_COMMIT",
    "PublicationModel",
    "WorkflowIdentity",
    "WorkflowPins",
    "canonical_hash",
    "deployed_prompt_hash",
    "deployed_workflow_pins",
    "execution_identity",
    "finance",
    "prompt_contract",
]

# Bump when model inputs or outputs change outside the declared templates and schemas.
BEHAVIOR_VERSION = 1
_publication = finance.publication
UZI_REPORT_VERSION = _publication.UZI_REPORT_VERSION
UZI_SOURCE_COMMIT = _publication.UZI_SOURCE_COMMIT
prompt_contract = _publication.prompt_contract


class PublicationModel(BaseModel):
    """Only these deployment settings affect the model used for a report."""

    model_config = ConfigDict(from_attributes=True, frozen=True)

    default_model: str = "gpt-5.6-luna"
    codex_reasoning_effort: str | None = None
    codex_model_provider: str = "openai"
    uzi_medium_analysis_reasoning_effort: str = "high"


class WorkflowIdentity(TypedDict):
    workflow_commit: str
    skill_version: str
    agent_workflow_mode: str
    snapshot_projection_version: str
    native_quant_auxiliary_replay_policy: str
    model_id: str


class WorkflowPins(WorkflowIdentity):
    model_parameters: dict[str, object]
    prompt_hash: str


@lru_cache(maxsize=1)
def deployed_prompt_hash() -> str:
    return deployed_workflow_pins()["prompt_hash"]


def deployed_workflow_pins(settings: object = None) -> WorkflowPins:
    model = (
        PublicationModel()
        if settings is None
        else PublicationModel.model_validate(settings)
    )
    parameters = {
        **execution_identity(),
        "reasoning_effort": model.codex_reasoning_effort,
        "stage_reasoning_policy": "Explicit UZI stage/profile overrides take precedence; pinned in prompt_hash",
        "sampling_parameters": "Codex runtime managed; temperature not configurable",
    }
    workflow: WorkflowIdentity = {
        "workflow_commit": UZI_SOURCE_COMMIT,
        "skill_version": UZI_REPORT_VERSION,
        "agent_workflow_mode": "full",
        "snapshot_projection_version": PROJECTION_VERSION,
        "native_quant_auxiliary_replay_policy": REPLAY_POLICY,
        "model_id": model.default_model,
    }
    # Keep the adapter checksum in the existing metadata, outside the prompt hash.
    behavior = {
        **workflow,
        "behavior_version": BEHAVIOR_VERSION,
        "workflow": prompt_contract(),
        "model": model.model_dump(),
        "parameters": {
            key: value
            for key, value in parameters.items()
            if key != "adapter_source_hash"
        },
    }
    return {
        **workflow,
        "model_parameters": parameters,
        "prompt_hash": canonical_hash(behavior),
    }
