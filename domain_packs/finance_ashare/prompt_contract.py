"""Published UZI instructions, output schemas and methodology identifiers."""

import json
from pathlib import Path

from . import prompt_templates
from .subagents.uzi_frozen_research import READER_INSTRUCTIONS
from .subagents.uzi_input_views import PROMPT_EVIDENCE_VIEW_VERSION
from .subagents.uzi_methodology import UZI_METHOD_VERSION
from .subagents.uzi_native_agent_protocol import (
    native_agent_protocol,
    native_factcheck_protocol,
)
from .subagents.uzi_panel_registry import PANEL_REGISTRY, UZI_PANEL_VERSION
from .subagents.uzi_roleplay_context import pinned_persona_context
from .vendor.uzi_3_9_2.runtime import UZI_REPORT_VERSION, UZI_SOURCE_COMMIT

__all__ = ["UZI_REPORT_VERSION", "UZI_SOURCE_COMMIT", "prompt_contract"]

PACK_ROOT = Path(__file__).resolve().parent
QUALITATIVE_MANUAL = (
    PACK_ROOT / "vendor/uzi_3_9_2/skill/references/task2.5-qualitative-deep-dive.md"
)


def prompt_contract() -> dict[str, object]:
    """Use the excerpts sent to the model, including the pinned persona material."""
    return {
        "methodology": UZI_METHOD_VERSION,
        "panel_version": UZI_PANEL_VERSION,
        "evidence_view": PROMPT_EVIDENCE_VIEW_VERSION,
        "templates": prompt_templates.TEMPLATES,
        "questions": prompt_templates.GROUP_QUESTIONS,
        "repair_hints": prompt_templates.ROLEPLAY_REPAIR_HINTS,
        "profile_effort": prompt_templates.PROFILE_REASONING_EFFORT,
        "reader": READER_INSTRUCTIONS,
        "qualitative": QUALITATIVE_MANUAL.read_text(encoding="utf-8"),
        "factcheck": native_factcheck_protocol(),
        "dimensions": native_agent_protocol("dimensions"),
        "narrative": native_agent_protocol("narrative"),
        "buy_zone": native_agent_protocol("buy_zone"),
        "warnings": native_agent_protocol("warning_review"),
        "roleplay": native_agent_protocol("roleplay"),
        "personas": pinned_persona_context([str(row["id"]) for row in PANEL_REGISTRY]),
        "schemas": {
            path.name: json.loads(path.read_text(encoding="utf-8"))
            for path in (PACK_ROOT / "artifact_schemas").glob("uzi*.json")
        },
    }
