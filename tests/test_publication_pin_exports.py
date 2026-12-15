"""Both consumers share publication behavior and the deployment cache."""

from types import SimpleNamespace

from research_system.market_data import runtime_pins as manifests
from research_system.strategies import runtime_pins as strategies
from research_system.strategies.contracts import report_conditions_template_document


def test_shared_publication_identity() -> None:
    assert strategies.deployed_prompt_hash is manifests.deployed_prompt_hash
    assert strategies.deployed_workflow_pins is manifests.deployed_workflow_pins
    assert strategies.PublicationModel is manifests.PublicationModel
    assert strategies.deployed_prompt_hash() == manifests.deployed_workflow_pins()["prompt_hash"]


def test_strategy_resolves_manifest_identity_without_mutating_draft() -> None:
    draft = report_conditions_template_document()
    original = draft.model_dump()
    settings = SimpleNamespace(default_model="offline-model", codex_reasoning_effort="medium")
    pins = manifests.deployed_workflow_pins(settings)
    published = strategies.resolve_publication_document(draft, settings)
    assert published.pins.model_id == pins["model_id"] == "offline-model"
    assert published.pins.model_parameters == pins["model_parameters"]
    assert published.pins.prompt_hash == pins["prompt_hash"]
    assert draft.model_dump() == original
