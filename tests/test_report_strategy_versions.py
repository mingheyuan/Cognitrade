from copy import deepcopy

import pytest

from research_system.common import hashing
from research_system.strategies.contracts import (
    StrategyDocument,
    StrategyDocumentV1,
    StrategyDocumentV2,
)
from research_system.strategies.orchestration import frozen_analysis_input_hashes
from research_system.strategies.reports.canonical import uzi_pin_hash
from research_system.strategies.reports.report_sets import report_pin_hash


@pytest.mark.parametrize("document", [StrategyDocumentV1(), StrategyDocumentV2()])
def test_published_prompt_affects_both_report_and_analysis_keys(document: StrategyDocument) -> None:
    original = report_pin_hash(document), uzi_pin_hash(document)
    updated = document.model_copy(deep=True)
    updated.pins.prompt_hash = "a" * 64
    assert report_pin_hash(updated) != original[0]
    assert uzi_pin_hash(updated) != original[1]
    assert (report_pin_hash(document), uzi_pin_hash(document)) == original


def test_manifest_without_evidence_retains_bundle_digest() -> None:
    digest = "d" * 64
    manifest = {"items": [{"symbol": "688012", "bundle_manifest_hash": digest}]}
    assert frozen_analysis_input_hashes(manifest, iter(["688012.SH"])) == {"688012.SH": digest}


def test_explicit_empty_evidence_has_own_namespace_even_without_workflow_pins() -> None:
    digest = "b" * 64
    manifest = {
        "items": [
            {
                "symbol": "688012.SH",
                "bundle_manifest_hash": digest,
                "context": {"evidence_bindings": []},
            }
        ]
    }
    before = deepcopy(manifest)
    expected = hashing.content_hash(
        {
            "version": "frozen-analysis-input-v2",
            "bundle_manifest_hash": digest,
            "evidence_bindings": [],
            "workflow_pins": {},
        }
    )
    assert frozen_analysis_input_hashes(manifest, ["688012.SH"]) == {"688012.SH": expected}
    assert manifest == before
