"""The installed finance provider supplies both strategy and publication pins."""

from domain_packs.finance_ashare import prompt_contract
from domain_packs.finance_ashare.vendor.uzi_3_9_2 import runtime
from research_system.runtime.domain_packs.finance import finance
from research_system.strategies import runtime_pins
from research_system.strategies.contracts import report_conditions_template_document


def test_registered_methodology_supplies_template_pins() -> None:
    pins = report_conditions_template_document().pins
    assert finance.methodology is runtime
    assert pins.uzi_methodology_version == runtime.UZI_REPORT_VERSION
    assert pins.uzi_source_commit == runtime.UZI_SOURCE_COMMIT


def test_publication_uses_the_original_workflow_contract() -> None:
    assert finance.publication is prompt_contract
    assert runtime_pins.prompt_contract is prompt_contract.prompt_contract
    assert runtime_pins.UZI_REPORT_VERSION == prompt_contract.UZI_REPORT_VERSION
    assert runtime_pins.UZI_SOURCE_COMMIT == prompt_contract.UZI_SOURCE_COMMIT
