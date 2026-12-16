from __future__ import annotations

import math
from collections.abc import Callable
from typing import (
    Literal,
    TypeAlias,
)

from pydantic import BaseModel, ConfigDict, Field, model_validator

DIMENSION_KEYS = tuple(
    f"{index}_{name}"
    for index, name in enumerate(
        (
            "basic",
            "financials",
            "kline",
            "macro",
            "peers",
            "chain",
            "research",
            "industry",
            "materials",
            "futures",
            "valuation",
            "governance",
            "capital_flow",
            "policy",
            "moat",
            "events",
            "lhb",
            "sentiment",
            "trap",
            "contests",
        )
    )
)
DERIVED_DIMENSION_KEYS = (
    "20_valuation_models",
    "21_research_workflow",
    "22_deep_methods",
)
QUALITATIVE_KEYS = frozenset(
    {
        "3_macro",
        "7_industry",
        "8_materials",
        "9_futures",
        "13_policy",
        "15_events",
    }
)

UZI_SCHOOLS = frozenset("ABCDEFGHI")


ProgressCallback: TypeAlias = Callable[[dict[str, object]], object]
ResearchProfile: TypeAlias = Literal["lite", "medium", "deep"]


class GroundedText(BaseModel):
    model_config = ConfigDict(extra="forbid")

    text: str = Field(min_length=20)
    evidence_paths: list[str] = Field(
        min_length=1,
        max_length=8,
        description="Exact full paths copied from ALLOWED_LEAF_EVIDENCE_PATHS.",
    )


class GroundedRound(BaseModel):
    model_config = ConfigDict(extra="forbid")

    text: str = Field(min_length=1)
    evidence_paths: list[str] = Field(
        min_length=1,
        max_length=6,
        description="Exact full paths copied from ALLOWED_LEAF_EVIDENCE_PATHS.",
    )


class AgentGreatDivide(BaseModel):
    model_config = ConfigDict(extra="forbid")

    punchline: str = Field(min_length=10)
    bull_say_rounds: list[GroundedRound] = Field(min_length=3)
    bear_say_rounds: list[GroundedRound] = Field(min_length=3)


class GroundedRisk(BaseModel):
    model_config = ConfigDict(extra="forbid")

    text: str = Field(min_length=1)
    evidence_paths: list[str] = Field(
        min_length=1,
        max_length=6,
        description="Exact full paths copied from ALLOWED_LEAF_EVIDENCE_PATHS.",
    )


class AgentBuyZone(BaseModel):
    model_config = ConfigDict(extra="forbid")

    # The pinned native validator treats an unavailable research price as a
    # warning. Keep that null distinct from an invented zero/spot-price anchor.
    price: float | None = Field(gt=0, allow_inf_nan=False)
    rationale: str = Field(min_length=5)
    basis_fields: list[str] = Field(
        max_length=6,
        description="Exact full numeric paths copied from ALLOWED_NUMERIC_BASIS_PATHS.",
    )
    calculation: str = Field(min_length=1)

    @model_validator(mode="after")
    def require_basis_for_numeric_price(self) -> AgentBuyZone:
        if self.price is not None and not self.basis_fields:
            raise ValueError(
                "numeric buy-zone price requires frozen numeric basis fields"
            )
        return self


class AgentBuyZones(BaseModel):
    model_config = ConfigDict(extra="forbid")

    value: AgentBuyZone
    growth: AgentBuyZone
    technical: AgentBuyZone
    youzi: AgentBuyZone


class AgentNarrative(BaseModel):
    model_config = ConfigDict(extra="forbid")

    core_conclusion: str = Field(min_length=20)
    conclusion_evidence_paths: list[str] = Field(
        min_length=1,
        max_length=10,
        description="Exact full paths copied from ALLOWED_LEAF_EVIDENCE_PATHS.",
    )
    risks: list[GroundedRisk] = Field(min_length=3)
    buy_zones: AgentBuyZones


class AgentAnalysisPayload(BaseModel):
    model_config = ConfigDict(extra="forbid")

    agent_reviewed: Literal[True]
    dim_commentary: dict[str, GroundedText] = Field(min_length=1)
    panel_insights: str = Field(min_length=30)
    panel_evidence_paths: list[str] = Field(
        min_length=1,
        max_length=10,
        description="Exact full paths copied from ALLOWED_LEAF_EVIDENCE_PATHS.",
    )
    great_divide_override: AgentGreatDivide | None = None
    narrative_override: AgentNarrative
    data_gap_acknowledged: dict[str, str]

    @model_validator(mode="after")
    def reject_unknown_dimensions(self) -> AgentAnalysisPayload:
        actual = set(self.dim_commentary)
        unknown = actual - set(DIMENSION_KEYS)
        if unknown:
            raise ValueError(
                f"dim_commentary contains unknown dimensions: {sorted(unknown)}"
            )
        return self


class AgentDimensionCommentary(BaseModel):
    model_config = ConfigDict(extra="forbid")

    dimension_id: str = Field(min_length=1, max_length=100)
    commentary: GroundedText


class AgentDataGapAcknowledgement(BaseModel):
    model_config = ConfigDict(extra="forbid")

    dimension_id: str = Field(min_length=1, max_length=100)
    reason: str = Field(min_length=1)


class AgentDimensionPayload(BaseModel):
    """Gateway-safe transport contract for UZI dimension commentary."""

    model_config = ConfigDict(extra="forbid")

    agent_reviewed: Literal[True]
    dimensions: list[AgentDimensionCommentary] = Field(min_length=1)
    data_gaps: list[AgentDataGapAcknowledgement]

    @model_validator(mode="after")
    def reject_duplicate_dimensions(self) -> AgentDimensionPayload:
        dimension_ids = [row.dimension_id for row in self.dimensions]
        if len(dimension_ids) != len(set(dimension_ids)):
            raise ValueError("dimensions contains duplicate dimension_id values")
        gap_ids = [row.dimension_id for row in self.data_gaps]
        if len(gap_ids) != len(set(gap_ids)):
            raise ValueError("data_gaps contains duplicate dimension_id values")
        return self


class AgentNarrativeCorePayload(BaseModel):
    """Gateway-safe transport contract for UZI synthesis without price zones."""

    model_config = ConfigDict(extra="forbid")

    panel_insights: str = Field(min_length=30)
    panel_evidence_paths: list[str] = Field(
        min_length=1,
        max_length=10,
        description="Exact full paths copied from ALLOWED_LEAF_EVIDENCE_PATHS.",
    )
    great_divide_override: AgentGreatDivide | None = None
    core_conclusion: str = Field(min_length=20)
    conclusion_evidence_paths: list[str] = Field(
        min_length=1,
        max_length=10,
        description="Exact full paths copied from ALLOWED_LEAF_EVIDENCE_PATHS.",
    )
    risks: list[GroundedRisk] = Field(min_length=3)


class AgentBuyZonePayload(BaseModel):
    """Gateway-safe transport contract for one grounded UZI price zone."""

    model_config = ConfigDict(extra="forbid")

    zone: AgentBuyZone


def buy_zones(zones: AgentBuyZones) -> tuple[tuple[str, AgentBuyZone], ...]:
    return (
        ("value", zones.value),
        ("growth", zones.growth),
        ("technical", zones.technical),
        ("youzi", zones.youzi),
    )


def debate_rounds(debate: AgentGreatDivide | None) -> list[GroundedRound]:
    if debate is None:
        return []
    return [*debate.bull_say_rounds, *debate.bear_say_rounds]


def validate_profile_payload(
    payload: AgentAnalysisPayload,
    *,
    expected_dimensions: tuple[str, ...],
    debate_required: bool,
) -> None:
    actual = set(payload.dim_commentary)
    expected = set(expected_dimensions)
    if actual != expected:
        raise ValueError(
            "dim_commentary does not match the selected UZI profile; "
            f"missing={sorted(expected - actual)}, extra={sorted(actual - expected)}"
        )
    if debate_required and payload.great_divide_override is None:
        raise ValueError(
            "great_divide_override is required for the full SKILL or deep UZI profile"
        )
    if not debate_required and payload.great_divide_override is not None:
        raise ValueError("great_divide_override is disabled for this UZI profile")


def validate_grounding(
    payload: AgentAnalysisPayload,
    *,
    allowed_paths: set[str],
    numeric_paths: set[str],
) -> None:
    paths: list[str] = []
    for row in payload.dim_commentary.values():
        paths.extend(row.evidence_paths)
    paths.extend(payload.panel_evidence_paths)
    paths.extend(payload.narrative_override.conclusion_evidence_paths)
    for position in debate_rounds(payload.great_divide_override):
        paths.extend(position.evidence_paths)
    for risk in payload.narrative_override.risks:
        paths.extend(risk.evidence_paths)
    unknown = sorted(set(paths) - allowed_paths)
    if unknown:
        raise ValueError(f"agent_analysis cited unknown evidence paths: {unknown[:20]}")
    for name, zone in buy_zones(payload.narrative_override.buy_zones):
        unknown_numeric = sorted(set(zone.basis_fields) - numeric_paths)
        if unknown_numeric:
            raise ValueError(
                f"buy_zones.{name} cited non-numeric or unknown basis fields: {unknown_numeric}"
            )
        if zone.price is not None and not math.isfinite(zone.price):
            raise ValueError(f"buy_zones.{name}.price must be finite")


def to_upstream_agent_analysis(payload: AgentAnalysisPayload) -> dict[str, object]:
    result = {
        "agent_reviewed": True,
        "dim_commentary": {
            key: row.text for key, row in payload.dim_commentary.items()
        },
        "panel_insights": payload.panel_insights,
        "narrative_override": {
            "core_conclusion": payload.narrative_override.core_conclusion,
            "risks": [row.text for row in payload.narrative_override.risks],
            "buy_zones": {
                name: {
                    "price": zone.price,
                    "rationale": zone.rationale,
                }
                for name, zone in buy_zones(payload.narrative_override.buy_zones)
            },
        },
        "data_gap_acknowledged": dict(payload.data_gap_acknowledged),
        "grounding": {
            "dim_commentary": {
                key: list(row.evidence_paths)
                for key, row in payload.dim_commentary.items()
            },
            "panel_insights": list(payload.panel_evidence_paths),
            "buy_zones": {
                name: {
                    "basis_fields": list(zone.basis_fields),
                    "calculation": zone.calculation,
                }
                for name, zone in buy_zones(payload.narrative_override.buy_zones)
            },
        },
    }
    if payload.great_divide_override is not None:
        result["great_divide_override"] = {
            "punchline": payload.great_divide_override.punchline,
            "bull_say_rounds": [
                row.text for row in payload.great_divide_override.bull_say_rounds
            ],
            "bear_say_rounds": [
                row.text for row in payload.great_divide_override.bear_say_rounds
            ],
        }
    return result
