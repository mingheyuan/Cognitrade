from __future__ import annotations

import json
import re
from collections.abc import Mapping
from copy import deepcopy
from difflib import get_close_matches
from typing import (
    Any,
    cast,
)

from domain_packs.finance_ashare import prompt_templates as prompts
from domain_packs.finance_ashare.subagents.runtime_inputs import (
    parse_records,
    parse_values,
)
from domain_packs.finance_ashare.subagents.uzi_analysis_payloads import (
    DERIVED_DIMENSION_KEYS,
    DIMENSION_KEYS,
    AgentAnalysisPayload,
    AgentGreatDivide,
    AgentNarrativeCorePayload,
    buy_zones,
    debate_rounds,
)
from research_system.common.numbers import to_float


def normalize_narrative_core_paths(
    payload: AgentNarrativeCorePayload,
    *,
    allowed_paths: set[str],
) -> None:
    payload.panel_evidence_paths = normalize_evidence_paths(
        payload.panel_evidence_paths,
        allowed_paths=allowed_paths,
        max_items=10,
    )
    payload.conclusion_evidence_paths = normalize_evidence_paths(
        payload.conclusion_evidence_paths,
        allowed_paths=allowed_paths,
        max_items=10,
    )
    for risk in payload.risks:
        risk.evidence_paths = normalize_evidence_paths(
            risk.evidence_paths,
            allowed_paths=allowed_paths,
            max_items=6,
        )
    _normalize_debate(payload.great_divide_override, allowed_paths)
    cited_paths = narrative_core_evidence_paths(payload)
    unknown_paths = cited_paths - allowed_paths
    if unknown_paths:
        raise ValueError(
            "narrative stage cited evidence outside its frozen projection: "
            f"{sorted(unknown_paths)[:20]}"
        )


def narrative_core_evidence_paths(
    payload: AgentNarrativeCorePayload,
) -> set[str]:
    cited_paths = set(payload.panel_evidence_paths)
    cited_paths.update(payload.conclusion_evidence_paths)
    cited_paths.update(path for risk in payload.risks for path in risk.evidence_paths)
    cited_paths.update(
        path
        for row in debate_rounds(payload.great_divide_override)
        for path in row.evidence_paths
    )
    return cited_paths


def _normalize_debate(
    debate: AgentGreatDivide | None, allowed_paths: set[str] | None
) -> None:
    for position in debate_rounds(debate):
        position.evidence_paths = normalize_evidence_paths(
            position.evidence_paths, allowed_paths=allowed_paths, max_items=6
        )


def normalize_payload_paths(
    payload: AgentAnalysisPayload,
    *,
    allowed_paths: set[str] | None = None,
) -> None:
    """Canonicalize paths and expand real JSON containers to leaf evidence.

    Structured models occasionally cite a real list/dict container such as
    ``roe_history`` instead of one of its concrete children. The host's frozen
    reference transport is leaf-only, so mechanically replace only ancestors
    that have real descendants in the frozen ArtifactBoard payload.  Unknown
    paths are preserved and still fail the grounding gate.
    """

    for row in payload.dim_commentary.values():
        row.evidence_paths = normalize_evidence_paths(
            row.evidence_paths,
            allowed_paths=allowed_paths,
            max_items=8,
        )
    payload.panel_evidence_paths = normalize_evidence_paths(
        payload.panel_evidence_paths,
        allowed_paths=allowed_paths,
        max_items=10,
    )
    payload.narrative_override.conclusion_evidence_paths = normalize_evidence_paths(
        payload.narrative_override.conclusion_evidence_paths,
        allowed_paths=allowed_paths,
        max_items=10,
    )
    _normalize_debate(payload.great_divide_override, allowed_paths)
    for risk in payload.narrative_override.risks:
        risk.evidence_paths = normalize_evidence_paths(
            risk.evidence_paths,
            allowed_paths=allowed_paths,
            max_items=6,
        )
    for _, zone in buy_zones(payload.narrative_override.buy_zones):
        zone.basis_fields = normalize_evidence_paths(
            zone.basis_fields,
            allowed_paths=allowed_paths,
            max_items=6,
        )


def normalize_evidence_paths(
    paths: list[str],
    *,
    allowed_paths: set[str] | None,
    max_items: int | None = None,
) -> list[str]:
    normalized: list[str] = []
    for raw_path in paths:
        candidates: list[str]
        resolved = False
        raw_text = str(raw_path).strip()
        fragments = [
            fragment.strip()
            for fragment in re.split(r"(?:、|，|,|；|;|\n)+", raw_text)
            if fragment.strip()
        ]
        if allowed_paths is not None and len(fragments) > 1:
            split_candidates: list[str] = []
            split_resolved = True
            for fragment in fragments:
                fragment_candidates, fragment_resolved = _resolve_evidence_path(
                    fragment,
                    allowed_paths=allowed_paths,
                )
                if not fragment_resolved:
                    split_resolved = False
                    break
                split_candidates.extend(fragment_candidates)
            if split_resolved:
                candidates = split_candidates
                resolved = True
        if not resolved:
            candidates, _resolved = _resolve_evidence_path(
                raw_text,
                allowed_paths=allowed_paths,
            )
        for candidate in candidates:
            if candidate not in normalized:
                normalized.append(candidate)
    return normalized[:max_items] if max_items is not None else normalized


def evidence_path_retry_feedback(
    unknown_rows: dict[str, list[str]],
    *,
    allowed_paths: set[str],
) -> str:
    """Build deterministic repair guidance without accepting an unknown path.

    The host's frozen grounding gate rejects every model-invented leaf. This guidance
    only makes the closest frozen candidates explicit so the model can repair
    the failed stage instead of regenerating all previously valid stages.
    """

    allowed = sorted(allowed_paths)
    rows: list[dict[str, object]] = []
    for dimension_id, paths in sorted(unknown_rows.items()):
        for raw_path in paths:
            path = canonical_evidence_path(raw_path, allowed_paths=allowed_paths)
            candidates: list[str] = []
            scalar_parent = re.sub(r"\[\d+\]$", "", path)
            if scalar_parent in allowed_paths:
                candidates.append(scalar_parent)
            dimension_prefix = f"raw.dimensions.{dimension_id}."
            dimension_paths = [
                candidate
                for candidate in allowed
                if candidate.startswith(dimension_prefix)
            ]
            for candidate in get_close_matches(
                path,
                dimension_paths or allowed,
                n=6,
                cutoff=0.25,
            ):
                if candidate not in candidates:
                    candidates.append(candidate)
            rows.append(
                {
                    "dimension_id": dimension_id,
                    "rejected_path": raw_path,
                    "closest_frozen_leaf_candidates": candidates[:6],
                }
            )
    feedback = json.dumps(rows, ensure_ascii=False, separators=(",", ":"))
    return prompts.TEMPLATES["evidence_repair"].format(feedback=feedback)


def _resolve_evidence_path(
    raw_path: str,
    *,
    allowed_paths: set[str] | None,
) -> tuple[list[str], bool]:
    """Resolve only exact frozen leaves or their real JSON containers.

    Models occasionally place two valid paths in one array element.  Splitting
    is accepted only when every fragment resolves mechanically against the
    frozen allowlist.  Any unknown child remains untouched and fails the
    grounding gate; this helper never guesses a sibling field.
    """

    path = canonical_evidence_path(raw_path, allowed_paths=allowed_paths)
    if allowed_paths is None or path in allowed_paths:
        return [path], True
    exact_prefixes = [
        candidate
        for candidate in allowed_paths
        if path.startswith(candidate)
        and len(path) > len(candidate)
        # A real child path can only continue with ``.`` or ``[``. Any other
        # directly appended suffix is transport/prose noise after an exact
        # frozen leaf and can be removed without guessing another field.
        and path[len(candidate)] not in ".["
    ]
    if exact_prefixes:
        # Recover only an exact frozen leaf followed by prose or punctuation.
        # A dotted/bracketed unknown child remains invalid.
        return [max(exact_prefixes, key=len)], True
    object_prefix = f"{path}."
    array_prefix = f"{path}["
    descendants = sorted(
        candidate
        for candidate in allowed_paths
        if candidate.startswith((object_prefix, array_prefix))
    )
    if descendants:
        return descendants, True
    return [path], False


def _is_frozen_evidence_path(path: str, allowed_paths: set[str]) -> bool:
    return path in allowed_paths or any(
        candidate.startswith((f"{path}.", f"{path}[")) for candidate in allowed_paths
    )


def _qualify_evidence_path(path: str) -> str:
    if path.startswith("dimensions."):
        return f"raw.{path}"
    if any(
        path.startswith(f"{key}.") for key in (*DIMENSION_KEYS, *DERIVED_DIMENSION_KEYS)
    ):
        return f"raw.dimensions.{path}"
    return path


def canonical_evidence_path(
    path: str,
    *,
    allowed_paths: set[str] | None = None,
) -> str:
    normalized = _qualify_evidence_path(str(path).strip())
    # A real copied field/container wins over both numeric and legacy aliases.
    if allowed_paths is not None and _is_frozen_evidence_path(
        normalized, allowed_paths
    ):
        return normalized
    if normalized.startswith("10_valuation_models."):
        normalized = "20_valuation_models." + normalized.removeprefix(
            "10_valuation_models."
        )
    normalized = _qualify_evidence_path(normalized)
    if normalized.startswith("raw.dimensions.10_valuation_models."):
        normalized = "raw.dimensions.20_valuation_models." + normalized.removeprefix(
            "raw.dimensions.10_valuation_models."
        )
    normalized = {
        "raw.dimensions.2_kline.data.indicators.ma_align": (
            "raw.dimensions.2_kline.data.ma_align"
        ),
        "raw.dimensions.2_kline.data.indicators.macd": (
            "raw.dimensions.2_kline.data.macd"
        ),
    }.get(normalized, normalized)
    if allowed_paths is None:
        # Preserve the legacy shorthand API when no frozen schema is supplied.
        return re.sub(r"\.(\d+)(?=\.|$)", r"[\1]", normalized)
    result, end = "", 0
    for match in re.finditer(r"\.(\d+)(?=\.|$)", normalized):
        result += normalized[end : match.start()]
        dictionary_path = result + match.group(0)
        array_path = result + f"[{match.group(1)}]"
        # Convert dotted digits only when the frozen structure has that array.
        # Years/numeric object keys must keep the exact advertised identity.
        result = (
            array_path
            if (
                not _is_frozen_evidence_path(dictionary_path, allowed_paths)
                and _is_frozen_evidence_path(array_path, allowed_paths)
            )
            else dictionary_path
        )
        end = match.end()
    return result + normalized[end:]


def compact_analysis_value(
    value: Any,
    *,
    depth: int = 0,
    path: str = "",
    truncations: list[dict[str, object]] | None = None,
    indexed_sequences: bool = False,
    max_sequence_items: int | None = 30,
    max_text_chars: int = 1200,
) -> Any:
    from domain_packs.finance_ashare.subagents.uzi_input_views import (
        compact_evidence_view,
    )

    return compact_evidence_view(
        value,
        path=path,
        truncations=truncations,
        excluded_keys=frozenset({"_uzi_raw_result"}),
        indexed_sequences=indexed_sequences,
        max_sequence_items=max_sequence_items,
        max_text_chars=max_text_chars,
    )


def compact_raw_for_agent(
    raw: Mapping[str, object],
    *,
    truncations: list[dict[str, object]] | None = None,
) -> dict[str, object]:
    """Project raw UZI dimensions with index-preserving sequence sampling so large arrays never inflate past the 500k budget."""
    from domain_packs.finance_ashare.subagents.uzi_input_views import (
        UziInputBudgetExceeded,
    )

    last_exc: UziInputBudgetExceeded | None = None
    for max_seq, max_txt in ((16, 800), (10, 600), (6, 400)):
        attempt_notices: list[dict[str, object]] = []
        try:
            view = compact_analysis_value(
                raw,
                path="raw",
                truncations=attempt_notices,
                indexed_sequences=True,
                max_sequence_items=max_seq,
                max_text_chars=max_txt,
            )
            if truncations is not None:
                truncations.extend(attempt_notices)
            return cast(dict[str, object], view)
        except UziInputBudgetExceeded as exc:
            last_exc = exc
    assert last_exc is not None
    raise last_exc


def compact_panel_for_agent(
    panel: Mapping[str, object],
    *,
    school: str | None = None,
    truncations: list[dict[str, object]] | None = None,
) -> dict[str, object]:
    """Keep every UZI seat and the methodology needed by Tasks3.3/4.

    The generic list compactor intentionally caps arbitrary arrays, but UZI's
    panel is a completeness contract: truncating at 30 silently drops valid
    investors. Rule IDs alone cannot explain why a condition passed/failed;
    preserve those objects and actual persona reasoning, not just headlines.
    """

    member_key = "investors" if isinstance(panel.get("investors"), list) else "votes"
    compact = {
        str(key): compact_analysis_value(
            value, path=f"panel.{key}", truncations=truncations
        )
        for key, value in panel.items()
        if key not in {"votes", "investors", "per_investor_override"}
    }
    votes: list[dict[str, object]] = []
    for row in parse_records(panel.get(member_key)):
        if school and str(row.get("school") or row.get("group") or "") != school:
            continue
        votes.append(
            _compact_vote(row, f"panel.{member_key}[{len(votes)}]", truncations)
        )
    from domain_packs.finance_ashare.subagents.uzi_input_views import (
        compact_evidence_view,
    )

    # Fail explicitly on an oversized panel instead of silently truncating
    # the complete methodology that the narrative is required to review.
    compact[member_key] = compact_evidence_view(
        votes,
        max_sequence_items=None,
        max_text_chars=500_000,
        path=f"panel.{member_key}",
        truncations=truncations,
    )
    overrides = panel.get("per_investor_override")
    if isinstance(overrides, dict):
        compact["per_investor_override"] = {
            str(key): compact_analysis_value(
                value,
                path=f"panel.per_investor_override.{key}",
                truncations=truncations,
            )
            for key, value in overrides.items()
        }
    compact["seat_count"] = len(votes)
    return compact


def _indexed_sequence_items(value: Any) -> dict[str, object] | None:
    if (
        isinstance(value, dict)
        and len(value) == 1
        and "__uzi_indexed_sequence__" in value
    ):
        seq = value["__uzi_indexed_sequence__"]
        if isinstance(seq, dict) and isinstance(seq.get("items"), dict):
            return cast(dict[str, object], seq["items"])
    return None


def leaf_paths(value: Any, prefix: str = "") -> list[str]:
    from domain_packs.finance_ashare.subagents.uzi_input_views import is_prompt_omission

    if is_prompt_omission(value):
        return []
    indexed_items = _indexed_sequence_items(value)
    paths: list[str] = []
    if indexed_items is not None:
        for index_key, item in indexed_items.items():
            child = f"{prefix}[{index_key}]"
            paths.extend(leaf_paths(item, child))
        return paths or ([prefix] if prefix else [])
    if isinstance(value, dict):
        for key, item in value.items():
            child = f"{prefix}.{key}" if prefix else str(key)
            paths.extend(leaf_paths(item, child))
        return paths or ([prefix] if prefix else [])
    if isinstance(value, list):
        for index, item in enumerate(value):
            child = f"{prefix}[{index}]"
            paths.extend(leaf_paths(item, child))
        return paths or ([prefix] if prefix else [])
    return [prefix] if prefix else []


def path_value(root: Any, path: str) -> Any:
    current = root
    for token in path.replace("]", "").replace("[", ".").split("."):
        if token == "":
            continue
        indexed_items = _indexed_sequence_items(current)
        if indexed_items is not None:
            if token not in indexed_items:
                raise KeyError(path)
            current = indexed_items[token]
        elif isinstance(current, list):
            try:
                current = current[int(token)]
            except (ValueError, IndexError):
                raise KeyError(path) from None
        elif isinstance(current, dict):
            if token not in current:
                raise KeyError(path)
            current = current[token]
        else:
            raise KeyError(path)
    return current


def path_number(root: object, path: str) -> float | None:
    try:
        current = path_value(root, path)
    except KeyError:
        # Absent evidence has no numerical basis. Unknown citations fail grounding separately.
        current = None
    return to_float(current)


def _compact_vote(
    row: Mapping[str, object], prefix: str, truncations: list[dict[str, object]] | None
) -> dict[str, object]:
    vote: dict[str, object] = {
        key: compact_analysis_value(
            row.get(key), path=f"{prefix}.{key}", truncations=truncations
        )
        for key in (
            "investor_id",
            "name",
            "perspective_label",
            "school",
            "group",
            "mandate",
            "signal",
            "confidence",
            "score",
            "verdict",
            "headline",
            "weight_pass",
            "weight_total",
            "pass_count",
            "fail_count",
            "skipped_rule_count",
            "skip_reason",
            "ideal_price",
            "period",
            "time_horizon",
            "position_sizing",
        )
        if key in row
    }
    for key in (
        "reasoning",
        "comment",
        "pass",
        "fail",
        "pass_rules",
        "fail_rules",
        "what_would_change_my_mind",
    ):
        if key in row:
            vote[key] = deepcopy(row[key])
    for source_keys, target_key in (
        (("pass_rules", "pass"), "pass_rule_ids"),
        (("fail_rules", "fail"), "fail_rule_ids"),
    ):
        source_rows: list[object] = next(
            (
                parse_values(row[source_key])
                for source_key in source_keys
                if row.get(source_key)
            ),
            [],
        )
        vote[target_key] = [
            str(item.get("rule_id") or item.get("id") or item.get("name") or "")
            for item in source_rows
            if isinstance(item, dict)
            and str(item.get("rule_id") or item.get("id") or item.get("name") or "")
        ]
    return vote
