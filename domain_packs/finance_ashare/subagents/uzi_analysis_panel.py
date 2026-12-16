from __future__ import annotations

import importlib
import os
from collections import Counter
from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from copy import deepcopy
from dataclasses import dataclass
from pathlib import Path
from typing import (
    TypedDict,
    cast,
)

from domain_packs.finance_ashare.subagents.runtime_inputs import (
    parse_records,
    parse_section,
    parse_values,
)
from domain_packs.finance_ashare.subagents.uzi_analysis_payloads import (
    DIMENSION_KEYS,
    UZI_SCHOOLS,
)
from domain_packs.finance_ashare.vendor.uzi_3_9_2.runtime import (
    UZI_ENVIRONMENT_LOCK,
    Uzi392FetcherRuntime,
    uzi_snapshot_scoring_scope,
)
from research_system.common.records import parse_optional_record, parse_record_field

_NATIVE_COMPUTATION_VERSION = "uzi-3.9.4-native-computation-v1"


def initialize_native_imports() -> None:
    Uzi392FetcherRuntime(
        workspace_root=Path(__file__).resolve().parents[3] / "workspace"
    )


@contextmanager
def uzi_native_environment(*, profile: str, school: str | None) -> Iterator[None]:
    """Expose request-local settings to the pinned functions that read env.

    UZI's native Python functions intentionally read ``UZI_DEPTH``,
    ``UZI_LITE`` and ``UZI_SCHOOL``. Agent OS can execute requests in parallel,
    so mutate those process variables only while an upstream call is running
    and restore the previous values before releasing the lock.
    """

    selected_school = str(school or "").strip().upper()
    if selected_school and selected_school not in UZI_SCHOOLS:
        raise ValueError("school must be one of A, B, C, D, E, F, G, H or I")
    initialize_native_imports()
    native_profile = importlib.import_module("lib.analysis_profile").get_profile(
        profile
    )
    updates = {
        "UZI_DEPTH": profile,
        "UZI_LITE": "1" if profile == "lite" else "0",
        "UZI_DDG_BUDGET": str(native_profile.ddg_budget),
        "UZI_FUND_STATS_TOP": str(native_profile.fund_stats_top_n),
        "UZI_SCHOOL": selected_school or None,
    }
    with UZI_ENVIRONMENT_LOCK:
        previous = {key: os.environ.get(key) for key in updates}
        try:
            for key, value in updates.items():
                if value is None:
                    os.environ.pop(key, None)
                else:
                    os.environ[key] = value
            with uzi_snapshot_scoring_scope():
                yield
        finally:
            for key, value in previous.items():
                if value is None:
                    os.environ.pop(key, None)
                else:
                    os.environ[key] = value


def profile_dimension_keys(profile: str) -> tuple[str, ...]:
    """Return the exact upstream fetcher contract for one explicit profile.

    Agent OS runs different research profiles concurrently, so the native
    boundary must never infer this value from process-wide ``UZI_DEPTH``.
    """

    initialize_native_imports()
    native_profile = importlib.import_module("lib.analysis_profile").get_profile(
        profile
    )
    enabled = set(native_profile.fetchers_enabled)
    return tuple(key for key in DIMENSION_KEYS if key in enabled)


def workflow_dimension_keys(
    profile: str,
    *,
    full_agent_workflow: bool,
) -> tuple[str, ...]:
    """Return the dimensions the selected workflow must actually review.

    UZI's executable root collector currently traverses the full 20-fetcher
    registry for every depth, and its SKILL.md full Agent path requires the
    analyst to inspect every collected dimension.  The depth profile still
    controls network/model budgets; only the explicit quick/profile path may
    retain the narrower seven-dimension Lite contract.
    """

    if full_agent_workflow:
        return DIMENSION_KEYS
    return profile_dimension_keys(profile)


def scoring_excluded_dimensions(raw: dict[str, object]) -> set[str]:
    return {
        str(key)
        for key, value in dict(parse_section(raw.get("dimensions"))).items()
        if isinstance(value, dict) and value.get("_excluded_from_scoring") is True
    }


def apply_scoring_exclusions(
    scored: dict[str, object],
    raw: dict[str, object],
) -> dict[str, object]:
    """Compatibility boundary: PIT disclosures never alter native weights."""
    return scored


def deep_methods_compatible_raw(raw: dict[str, object]) -> dict[str, object]:
    """Recover a nullable optional mapping for UZI's deep-method reader.

    UZI 3.9.4 sanitizes nullable feature values at each modeling
    boundary, but ``build_competitive_analysis`` can still call ``.get`` on a
    present ``14_moat.data.scores=None`` value. Normalize only the computation
    copy so the canonical raw evidence and native gate result remain unchanged.
    """

    compatible = deepcopy(raw)
    dimensions = parse_optional_record(compatible.get("dimensions"))
    if dimensions is None:
        return compatible
    data = parse_record_field(dimensions.get("14_moat"), "data")
    if data is not None and data.get("scores") is None:
        data["scores"] = {}
    return compatible


@dataclass(frozen=True)
class _Consensus:
    value: float
    votes: dict[str, int]
    signals: dict[str, int]
    formula: dict[str, object]


_NEUTRAL_WEIGHT = 0.6
_SCORE_WEIGHT = 0.65
_VOTE_WEIGHT = 0.35
_POLARIZE_K = 1.3


def _polarize(value: float) -> float:
    return max(0.0, min(100.0, 50.0 + (value - 50.0) * _POLARIZE_K))


def _school_verdict(value: float) -> str:
    if value >= 80:
        return "重仓"
    if value >= 65:
        return "买入"
    if value >= 50:
        return "关注"
    if value >= 35:
        return "谨慎"
    return "回避"


def _consensus(consensus_investors: list[dict[str, object]]) -> _Consensus:
    vote_keys = {
        "强烈买入": "strongly_buy",
        "买入": "buy",
        "关注": "watch",
        "观望": "wait",
        "回避": "avoid",
        "不适合": "skip",
    }

    vote_distribution = dict.fromkeys(
        ("strongly_buy", "buy", "watch", "wait", "avoid", "n_a", "skip"), 0
    )
    signal_distribution = dict.fromkeys(("bullish", "neutral", "bearish", "skip"), 0)
    for investor in consensus_investors:
        vote_key = vote_keys.get(str(investor.get("verdict") or ""), "n_a")
        vote_distribution[vote_key] += 1
        signal = str(investor.get("signal") or "skip")
        signal_distribution[signal if signal in signal_distribution else "skip"] += 1

    active = [row for row in consensus_investors if row.get("signal") != "skip"]
    bullish = signal_distribution["bullish"]
    neutral = signal_distribution["neutral"]
    bearish = signal_distribution["bearish"]
    score_mean = (
        sum(float(cast(float | str, row.get("score") or 0.0)) for row in active)
        / len(active)
        if active
        else 50.0
    )
    vote_weighted = (bullish + _NEUTRAL_WEIGHT * neutral) / max(len(active), 1) * 100.0
    consensus_raw = _SCORE_WEIGHT * score_mean + _VOTE_WEIGHT * vote_weighted
    consensus = _polarize(consensus_raw)

    return _Consensus(
        consensus,
        vote_distribution,
        signal_distribution,
        {
            "version": "v2.15.5 · polarize(0.65*score_mean + 0.35*vote_weighted, k=1.3)",
            "score_weight": _SCORE_WEIGHT,
            "vote_weight": _VOTE_WEIGHT,
            "neutral_weight": _NEUTRAL_WEIGHT,
            "polarize_k": _POLARIZE_K,
            "score_mean": round(score_mean, 2),
            "vote_weighted": round(vote_weighted, 2),
            "consensus_raw": round(consensus_raw, 2),
            "consensus_final": round(consensus, 2),
            "bullish": bullish,
            "neutral_weighted": round(neutral * _NEUTRAL_WEIGHT, 2),
            "bearish": bearish,
            "skip": signal_distribution["skip"],
            "active": len(active),
        },
    )


def _school_scores(
    panel: Mapping[str, object], consensus_investors: list[dict[str, object]]
) -> dict[str, dict[str, object]]:
    existing_schools = dict(parse_section(panel.get("school_scores")))
    schools: dict[str, dict[str, object]] = {}
    grouped: dict[str, list[dict[str, object]]] = {}
    for investor in consensus_investors:
        grouped.setdefault(str(investor.get("group") or "?"), []).append(investor)
    for group in sorted(grouped):
        members = grouped[group]
        active_members = [row for row in members if row.get("signal") != "skip"]
        counts = Counter(str(row.get("signal") or "skip") for row in members)
        if active_members:
            group_score_mean = sum(
                float(cast(float | str, row.get("score") or 0.0))
                for row in active_members
            ) / len(active_members)
            group_vote = (
                (counts["bullish"] + _NEUTRAL_WEIGHT * counts["neutral"])
                / len(active_members)
                * 100.0
            )
            group_consensus = _polarize(
                _SCORE_WEIGHT * group_score_mean + _VOTE_WEIGHT * group_vote
            )
        else:
            group_score_mean = 0.0
            group_vote = 0.0
            group_consensus = 0.0
        dominant_signal = (
            max(
                ("bullish", "neutral", "bearish"),
                key=lambda signal: counts[signal],
            )
            if active_members
            else "skip"
        )
        metadata = dict(parse_section(existing_schools.get(group)))
        schools[group] = {
            "group": group,
            "label": str(metadata.get("label") or group),
            "desc": str(metadata.get("desc") or ""),
            "n_members": len(members),
            "n_active": len(active_members),
            "consensus": round(group_consensus, 1),
            "avg_score": round(group_score_mean, 1),
            "vote_consensus": round(group_vote, 1),
            "score_mean": round(group_score_mean, 1),
            "verdict": _school_verdict(group_consensus) if active_members else "不适合",
            "bullish": counts["bullish"],
            "neutral": counts["neutral"],
            "bearish": counts["bearish"],
            "skip": counts["skip"],
            "dominant_signal": dominant_signal,
        }

    return schools


def _hollow_votes(
    investors: list[dict[str, object]], grounded_override_ids: set[str] | None
) -> dict[str, object]:
    grounded_ids = {str(value) for value in (grounded_override_ids or set())}
    active_long = [
        row
        for row in investors
        if row.get("mandate") != "short" and row.get("signal") != "skip"
    ]
    hollow_ids = [
        str(row.get("investor_id") or "")
        for row in active_long
        if (row.get("score") or 0) == 0
        and not row.get("pass")
        and not row.get("fail")
        and not (
            str(row.get("investor_id") or "") in grounded_ids
            and len(str(row.get("headline") or "").strip()) >= 8
            and len(str(row.get("reasoning") or "").strip()) >= 20
        )
    ]
    hollow_pct = (
        round(len(hollow_ids) / len(active_long) * 100, 0) if active_long else 0
    )
    consensus_valid = hollow_pct < 20

    return {
        "consensus_valid": consensus_valid,
        "hollow_verdicts": len(hollow_ids),
        "hollow_pct": hollow_pct,
        "hollow_ids": hollow_ids,
        "consensus_warning": (
            None
            if consensus_valid
            else (
                f"共识分不可采信：{len(hollow_ids)}/{len(active_long)} 位多头评委"
                f"（{hollow_pct:.0f}%）没有任何有效规则或 Agent 证据。"
            )
        ),
    }


def score_native_panel(
    panel: Mapping[str, object],
    investors: list[dict[str, object]],
    grounded_override_ids: set[str] | None,
) -> dict[str, object]:
    short_consensus = dict(parse_section(panel.get("short_consensus")))
    short_ids = {
        str(row.get("id") or row.get("investor_id") or "")
        for row in parse_records(short_consensus.get("top_short_candidates"))
    }
    consensus_investors = [
        row for row in investors if str(row.get("investor_id") or "") not in short_ids
    ]
    consensus = _consensus(consensus_investors)
    schools = _school_scores(panel, consensus_investors)
    hollow = _hollow_votes(investors, grounded_override_ids)
    recomputed = dict(panel)
    recomputed.update(
        {
            "ticker": panel.get("ticker"),
            "panel_consensus": round(consensus.value, 1),
            **hollow,
            "vote_distribution": consensus.votes,
            "signal_distribution": consensus.signals,
            "investors": investors,
            "school_scores": schools,
            "consensus_formula": consensus.formula,
        }
    )
    return recomputed


def align_feature_identity(
    features: dict[str, object],
    raw: dict[str, object],
) -> dict[str, object]:
    """Prefer the parsed UZI root identity over suffix-only feature inference.

    ``stock_features.extract_features`` infers the market from ``raw.ticker``.
    Pipeline root transport can legitimately keep ``ticker=688041`` beside
    ``full=688041.SH`` and ``market=A``; suffix-only inference would therefore
    label the A-share as US and make every A-share-only persona skip it.
    """

    aligned = dict(features)
    market = str(raw.get("market") or "").strip().upper()
    normalized_market = {
        "A": "A",
        "CN_EQUITY": "A",
        "H": "HK",
        "HK": "HK",
        "U": "US",
        "US": "US",
    }.get(market)
    if normalized_market:
        aligned["market"] = normalized_market
    full = str(raw.get("full") or "").strip()
    if full:
        aligned["ticker"] = full
    code = str(raw.get("code") or "").strip()
    if code:
        aligned["code"] = code
    return aligned


def native_panel_with_overrides(
    panel: dict[str, object],
    overrides: dict[str, object],
) -> dict[str, object]:
    """Prepare Agent context using exactly the pinned six-field merge.

    The legacy display projection recomputes scores and is not an upstream
    result. Keep even upstream's stale aggregates here so they are observable
    in parity checks; the quality audit must not silently rewrite them.
    """
    result = deepcopy(panel)
    by_id = {
        row.get("investor_id"): row
        for row in cast(list[dict[str, object]], parse_values(result.get("investors")))
    }
    for investor_id, value in overrides.items():
        row = parse_optional_record(by_id.get(investor_id))
        override = parse_optional_record(value)
        if row is None or override is None:
            continue
        for field in (
            "signal",
            "score",
            "headline",
            "reasoning",
            "comment",
            "verdict",
            "abstention_category",
            "skip_reason",
            "required_evidence",
        ):
            if field in override and override[field] is not None:
                row[field] = override[field]
        if row.get("signal") == "skip":
            row["score"] = None
        if not row.get("comment") and row.get("headline"):
            row["comment"] = row["headline"]
    return result


def validate_native_panel_overrides(
    panel: dict[str, object],
    overrides: dict[str, object],
    *,
    profile: str,
    school: str | None,
) -> None:
    """Validate overrides against the pinned native merge contract before analysis."""

    investors = deepcopy(parse_values(panel.get("investors")))
    if not investors or not overrides:
        return
    with uzi_native_environment(profile=profile, school=school):
        importlib.import_module("lib.panel_evidence").merge_investor_overrides(
            investors,
            overrides,
        )


class NativeComputation(TypedDict):
    features: dict[str, object]
    raw_after_derivation: dict[str, object]
    dimensions: dict[str, object]
    panel: dict[str, object]
    host_checks: dict[str, object]


def prepare_native_computation(
    raw: dict[str, object],
    *,
    profile: str,
    school: str | None,
) -> NativeComputation:
    """The production and replay entry for Tasks 1.5–3; no cache or LLM I/O."""
    working = deepcopy(raw)
    working_dimensions = cast(dict[str, object], working.setdefault("dimensions", {}))
    architecture_deltas = []
    with uzi_native_environment(profile=profile, school=school):
        native_features = importlib.import_module("lib.stock_features")
        modeling_features = native_features.sanitize_features(
            native_features.extract_features(working, working_dimensions)
        )
        methods = importlib.import_module("compute_deep_methods")
        dim20 = methods.compute_dim_20(modeling_features, working)
        working_dimensions["20_valuation_models"] = dim20
        dim21 = methods.compute_dim_21(modeling_features, working, dim20["data"])
        working_dimensions["21_research_workflow"] = dim21
        compatible = deep_methods_compatible_raw(working)
        if compatible != working:
            architecture_deltas.append(
                {
                    "code": "nullable_moat_scores_computation_copy",
                    "path": "dimensions.14_moat.data.scores",
                    "input_preserved": True,
                    "effect": "native nullable mapping crash avoided in compute_dim_22 only",
                }
            )
        working_dimensions["22_deep_methods"] = methods.compute_dim_22(
            modeling_features,
            compatible,
            dim20["data"],
            dim21["data"],
        )
        score_fns = importlib.import_module("lib.pipeline.score_fns")
        dimensions = score_fns.score_dimensions(working)
        panel = score_fns.generate_panel(dimensions, working)
        features = native_features.extract_features(working, working_dimensions)
    return {
        "features": features,
        "raw_after_derivation": working,
        "dimensions": dimensions,
        "panel": panel,
        "host_checks": {
            "computation_version": _NATIVE_COMPUTATION_VERSION,
            "architecture_deltas": architecture_deltas,
            "known_upstream_assumptions": [
                {
                    "path": "dimensions.22_deep_methods.data.portfolio_rebalance",
                    "code": "native_demo_position_not_user_holdings",
                    "execution_allowed": False,
                }
            ],
        },
    }


def synthesize_native(
    raw: dict[str, object],
    dimensions: dict[str, object],
    panel: dict[str, object],
    *,
    agent_analysis: dict[str, object] | None,
    profile: str,
    school: str | None,
    auxiliary_input: dict[str, object] | None = None,
    auxiliary_diagnostics: dict[str, object] | None = None,
) -> tuple[dict[str, object], dict[str, object]]:
    """Return the native mutated panel and synthesis, without host re-scoring."""
    from contextlib import nullcontext

    from research_system.market_data.quant_auxiliary import (
        replay_quant_auxiliary_recording,
    )

    result_panel = deepcopy(panel)
    with uzi_native_environment(profile=profile, school=school):
        scope = (
            replay_quant_auxiliary_recording(
                cast(
                    dict[str, object], parse_section(auxiliary_input.get("recording"))
                ),
                raw=raw,
                binding=cast(
                    dict[str, object], parse_section(auxiliary_input.get("binding"))
                ),
            )
            if auxiliary_input is not None
            else nullcontext({"status": "legacy_not_fixed"})
        )
        with scope as diagnostics:
            synthesis = importlib.import_module(
                "lib.pipeline.score_fns"
            ).generate_synthesis(
                raw,
                dimensions,
                result_panel,
                agent_analysis=deepcopy(agent_analysis),
            )
        if auxiliary_diagnostics is not None:
            auxiliary_diagnostics.update(diagnostics)
    return result_panel, synthesis
