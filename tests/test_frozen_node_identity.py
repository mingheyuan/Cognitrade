"""Report execution must check the model settings used to freeze the manifest."""

from dataclasses import replace

import pytest

from domain_packs.finance_ashare.subagents.runtime_evidence import (
    assert_frozen_workflow_identity,
)
from research_system.market_data.report_inputs import ReportInputError
from research_system.market_data.runtime_pins import (
    PublicationModel,
    deployed_workflow_pins,
)
from research_system.runtime.execution.core.execution_context import (
    ExecutionNodeContext,
)
from tests import test_finance_pack_tasks

context = test_finance_pack_tasks.context


@pytest.mark.parametrize("effort", [None, "low", "high"])
def test_frozen_node_accepts_its_own_model_settings(
    context: ExecutionNodeContext, effort: str | None
) -> None:
    settings = PublicationModel(codex_reasoning_effort=effort)
    context.node.inputs["report_data_manifest"] = {
        "workflow_pins": deployed_workflow_pins(settings)
    }
    assert_frozen_workflow_identity(replace(context, settings=settings))


@pytest.mark.parametrize(
    "frozen",
    [
        PublicationModel(),
        PublicationModel(codex_reasoning_effort="high"),
        PublicationModel(codex_reasoning_effort="low", default_model="other-model"),
    ],
)
def test_frozen_node_rejects_different_model_settings(
    context: ExecutionNodeContext, frozen: PublicationModel
) -> None:
    context.node.inputs["report_data_manifest"] = {
        "workflow_pins": deployed_workflow_pins(frozen)
    }
    current = PublicationModel(codex_reasoning_effort="low")
    with pytest.raises(ReportInputError) as error:
        assert_frozen_workflow_identity(replace(context, settings=current))
    assert error.value.code == "report_workflow_version_mismatch"
