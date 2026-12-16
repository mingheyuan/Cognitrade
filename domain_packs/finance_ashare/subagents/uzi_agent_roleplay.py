"""Agent-driven UZI full-workflow panel role-play owned by the Finance DomainPack.

The latest UZI SKILL.md treats the deterministic rule engine as reference
material only whenever the full Agent workflow is selected.  This module preserves that boundary
without importing or executing the external UZI project: persona YAML is
vendored as Pack data, Agent OS supplies the configured LLM provider, and the
validated overrides are written into the panel Artifact.
"""

from __future__ import annotations

import json
import logging
import re
from collections import Counter
from collections.abc import Iterable, Mapping, Sequence
from concurrent.futures import Future, ThreadPoolExecutor, as_completed
from copy import deepcopy
from dataclasses import dataclass
from hashlib import sha256
from math import isfinite
from pathlib import Path
from threading import Event, get_ident
from typing import Literal, NamedTuple, cast

import yaml
from pydantic import BaseModel, ConfigDict, Field, model_validator

from domain_packs.finance_ashare import prompt_templates as prompts
from domain_packs.finance_ashare.subagents.uzi_llm_support import (
    EXHAUSTED_MODEL_FAILURES,
    model_failure_record,
    parse_uzi_structured,
    resolve_uzi_llm_worker_count,
    submit_uzi_stage,
)
from domain_packs.finance_ashare.subagents.uzi_native_agent_protocol import (
    native_agent_protocol,
)
from domain_packs.finance_ashare.subagents.uzi_panel_profiles import get_profile
from domain_packs.finance_ashare.subagents.uzi_roleplay_context import (
    pinned_persona_context,
    roleplay_raw_summary,
)
from domain_packs.finance_ashare.subagents.uzi_stage_progress import (
    failed_stage_next_action,
    notify_stage_progress,
)
from research_system.runtime.event_store import record_runtime_failure

LATEST_UZI_SOURCE_COMMIT = "1306528f989987a79547d550f206ad93e48c5772"
_LOGGER = logging.getLogger("uvicorn.error")
_ROLEPLAY_STAGE_CACHE_SCHEMA_VERSION = "uzi-3.9.4-roleplay-stage-v2"
PERSONAS_DIR = (
    Path(__file__).resolve().parents[1]
    / "vendor"
    / "uzi_3_9_2"
    / "skill"
    / "personas"
)
_SIGNALS = {"bullish", "bearish", "neutral", "skip"}
AbstentionCategory = Literal[
    "market_not_applicable",
    "method_not_applicable",
    "strategy_out_of_scope",
    "conditions_not_met",
    "missing_model",
    "missing_data",
    "unverified_data",
    "school_locked",
    "unspecified",
]
_ABSTENTION_CATEGORIES = frozenset({
    "market_not_applicable",
    "method_not_applicable",
    "strategy_out_of_scope",
    "conditions_not_met",
    "missing_model",
    "missing_data",
    "unverified_data",
    "school_locked",
    "unspecified",
})
_GROUP_BATCHES: tuple[tuple[str, frozenset[str]], ...] = (
    ("A+B · 经典价值与成长", frozenset({"A", "B"})),
    ("C · 宏观对冲", frozenset({"C"})),
    ("D+E · 技术趋势与中国价投", frozenset({"D", "E"})),
    ("F · A股游资", frozenset({"F"})),
    ("G+H+I · 量化、科技领袖与AI瓶颈", frozenset({"G", "H", "I"})),
)


class AgentRoleplayVote(BaseModel):
    model_config = ConfigDict(extra="forbid")

    investor_id: str = Field(min_length=1)
    signal: Literal["bullish", "bearish", "neutral", "skip"]
    score: float | None = Field(default=None, ge=0, le=100, allow_inf_nan=False)
    headline: str = Field(min_length=1)
    reasoning: str = Field(min_length=1)
    comment: str | None = None
    verdict: str | None = None
    abstention_category: AbstentionCategory | None = None
    skip_reason: str | None = None
    required_evidence: list[str] | None = None
    override_rule_engine: bool
    override_reason: str | None = None

    @model_validator(mode="after")
    def validate_override(self) -> "AgentRoleplayVote":
        if self.override_rule_engine and not str(self.override_reason or "").strip():
            raise ValueError("override_reason is required when overriding the rule engine")
        if self.signal in {"bullish", "bearish", "neutral"}:
            if self.score is None or isinstance(self.score, bool) or not isfinite(self.score):
                raise ValueError("active signal requires a finite score in [0, 100]")
        else:
            self.score = None
        # Task3 requires concrete facts, not digits or a host keyword list.
        # Keep that obligation in the unchanged native protocol/content review;
        # structural acceptance alone never proves semantic grounding.
        return self


class AgentRoleplayBatch(BaseModel):
    model_config = ConfigDict(extra="forbid")

    agent_reviewed: Literal[True]
    group_label: str = Field(min_length=1)
    votes: list[AgentRoleplayVote] = Field(min_length=1)


@dataclass(frozen=True)
class Persona:
    investor_id: str
    name: str
    school: str
    group: str
    philosophy: str
    key_metrics: tuple[str, ...]
    avoids: tuple[str, ...]
    a_share_view: str
    voice: str
    famous_positions: tuple[str, ...]
    is_flagship: bool

    def prompt_block(self) -> str:
        status = (
            prompts.TEMPLATES["flagship"]
            if self.is_flagship
            else prompts.TEMPLATES["stub"]
        )
        sections = [
            prompts.TEMPLATES["persona_title"].format(
                name=self.name,
                investor=self.investor_id,
                group=self.group,
                status=status,
            ),
            prompts.TEMPLATES["persona_school"].format(school=self.school or "未标注"),
        ]
        if self.philosophy:
            sections.append(
                prompts.TEMPLATES["persona_philosophy"].format(
                    value=self.philosophy.strip()[:800]
                )
            )
        if self.key_metrics:
            sections.append(
                prompts.TEMPLATES["persona_metrics"].format(
                    value="\n".join(f"- {item}" for item in self.key_metrics[:8]),
                )
            )
        if self.avoids:
            sections.append(
                prompts.TEMPLATES["persona_avoids"].format(
                    value="\n".join(f"- {item}" for item in self.avoids[:6]),
                )
            )
        if self.a_share_view:
            sections.append(
                prompts.TEMPLATES["persona_market"].format(
                    value=self.a_share_view.strip()[:600]
                )
            )
        if self.voice:
            sections.append(
                prompts.TEMPLATES["persona_voice"].format(
                    value=self.voice.strip()[:500]
                )
            )
        if self.famous_positions:
            sections.append(
                prompts.TEMPLATES["persona_history"].format(
                    value="\n".join(f"- {item}" for item in self.famous_positions[:5]),
                )
            )
        return "\n".join(sections)


def load_persona(investor: dict[str, object]) -> Persona:
    investor_id = str(investor.get("investor_id") or investor.get("id") or "").strip()
    path = PERSONAS_DIR / f"{investor_id}.yaml"
    payload: dict[str, object] = {}
    if path.is_file():
        loaded = yaml.safe_load(path.read_text(encoding="utf-8"))
        if isinstance(loaded, dict):
            payload = loaded
    meta = payload.get("_meta")
    fallback = get_profile(investor_id, str(investor.get("school") or investor.get("group") or ""))
    return Persona(
        investor_id=investor_id,
        name=str(payload.get("name") or investor.get("perspective_label") or investor_id),
        school=str(payload.get("school") or investor.get("school") or ""),
        group=str(payload.get("group") or investor.get("school") or ""),
        philosophy=str(payload.get("philosophy") or ""),
        key_metrics=tuple(str(item) for item in _parse_panel_list(payload.get("key_metrics"))),
        avoids=tuple(str(item) for item in _parse_panel_list(payload.get("avoids"))),
        a_share_view=str(payload.get("a_share_view") or ""),
        voice=str(payload.get("voice") or fallback.get("time_horizon") or ""),
        famous_positions=tuple(
            str(item) for item in _parse_panel_list(payload.get("famous_positions"))
        ),
        is_flagship=bool(payload)
        and (not isinstance(meta, dict) or meta.get("status") != "auto_generated_stub"),
    )


class _Assignment(NamedTuple):
    label: str
    votes: list[dict[str, object]]
    prompt: str
    cache_path: Path | None


def _parse_votes(raw: object) -> list[dict[str, object]]:
    return [row for row in cast(Iterable[object], raw or []) if isinstance(row, dict)]


def _assigned_ids(votes: list[dict[str, object]]) -> list[str]:
    return [str(row.get("investor_id") or "") for row in votes]


def _repair_prompt(user_prompt: str, prior: Mapping[str, object]) -> str:
    user_prompt += prompts.TEMPLATES["roleplay_repair"].format(
        feedback=json.dumps(prior, ensure_ascii=False)
    )
    # The old votes.N/value_error pair cannot identify which custom
    # obligation failed. Explain only codes emitted by our validators;
    # unknown/legacy failures are not retrospectively guessed.
    hints = list(
        dict.fromkeys(
            prompts.ROLEPLAY_REPAIR_HINTS[reason["code"]]
            for reason in cast(Iterable[object], prior.get("validation_reasons", []))
            if isinstance(reason, dict) and reason.get("code") in prompts.ROLEPLAY_REPAIR_HINTS
        )
    )
    if hints:
        user_prompt += prompts.TEMPLATES["roleplay_hints"].format(hints="\n".join(hints))
    return user_prompt


class _RoleplayReview:
    """Track one panel, applying its votes only after every assignment passes."""

    def __init__(
        self,
        provider: object,
        profile: str,
        system_prompt: str,
        group_count: int,
        progress_callback: object,
    ) -> None:
        self.provider = provider
        self.profile = profile
        self.system_prompt = system_prompt
        self.group_count = group_count
        self.progress = progress_callback
        self.completed: list[AgentRoleplayBatch] = []
        self.errors: list[str] = []
        self.failures: list[dict[str, object]] = []

    def _notify(self, label: str, cache_reason: str | None, failure: Mapping[str, object] | None) -> None:
        if not callable(self.progress):
            return
        count = len(self.completed)
        notify_stage_progress(
            self.progress,
            {
                "current_action": f"UZI 评委分组 {count}/{self.group_count}：{label}",
                "next_action": failed_stage_next_action(failure)
                if failure
                else "继续剩余评委，完成后生成综合研判",
                "stage": f"roleplay_{label}",
                "stage_phase": "failed" if failure else "validated",
                "completed_stages": count,
                "stage_total": self.group_count,
                "progress_percent": round(count / self.group_count * 100),
                "progress_scope": "roleplay_groups",
                "cache_hit": cache_reason is not None,
                **({"cache_reason": cache_reason} if cache_reason is not None else {}),
            },
        )

    def _load_assignment(self, assignment: _Assignment) -> bool:
        label, votes, _, path = assignment
        cached = _load_roleplay_stage_cache(path)
        if cached is None:
            # A legacy assignment may only be reused with all its original members.
            legacy_path = _roleplay_stage_cache_path(
                self.provider,
                profile=self.profile,
                group_label=label,
                system_prompt=self.system_prompt,
                user_prompt=_batch_user_prompt(label, votes, include_assignment=False),
            )
            cached = _load_legacy_assignment_cache(legacy_path, label, votes)
            if cached is None:
                return False
            reason = "legacy_assignment_membership_validated"
        else:
            reason = "content_profile_source_prompt_match"
            try:
                validate_batch_members(cached, _assigned_ids(votes), expected_group_label=label)
            except ValueError as exc:
                _discard_roleplay_stage_cache(path, exc)
                return False
        self.completed.append(cached)
        self._notify(label, reason, None)
        return True

    def _prepare(
        self, label: str, votes: list[dict[str, object]], prior: Mapping[str, object] | None
    ) -> _Assignment | None:
        if prior and prior.get("kind") in EXHAUSTED_MODEL_FAILURES:
            self.failures.append(dict(prior))
            self.errors.append(f"{label}:{prior['kind']}:stage_budget_already_exhausted")
            self._notify(label, None, prior)
            return None
        prompt = _batch_user_prompt(label, votes)
        path = _roleplay_stage_cache_path(
            self.provider,
            profile=self.profile,
            group_label=label,
            system_prompt=self.system_prompt,
            user_prompt=prompt,
        )
        assignment = _Assignment(label, votes, prompt, path)
        if self._load_assignment(assignment):
            return None
        if prior:
            return _Assignment(label, votes, _repair_prompt(prompt, prior), path)
        return assignment

    def _collect(self, future: Future[AgentRoleplayBatch], assignment: _Assignment) -> None:
        label = assignment.label
        try:
            batch = future.result()
            validate_batch_members(batch, _assigned_ids(assignment.votes), expected_group_label=label)
            self.completed.append(batch)
            _write_roleplay_stage_cache(assignment.cache_path, batch)
            self._notify(label, None, None)
        except Exception as exc:  # noqa: BLE001 - A failed assignment retains its own stage error at the Deep gate.
            record_runtime_failure("uzi.roleplay_group", exc)
            failure = model_failure_record(exc, stage=f"roleplay_{label}")
            self.failures.append(failure)
            self._notify(label, None, failure)
            self.errors.append(
                f"{label}:{exc.__class__.__name__}:{str(exc)[:300]} fields={failure.get('validation_fields', [])}"
            )

    def evaluate(
        self,
        batches: list[tuple[str, list[dict[str, object]]]],
        previous: Mapping[object, Mapping[str, object]],
        cancellation: Event | None,
    ) -> None:
        pending = []
        for label, votes in batches:
            assignment = self._prepare(label, votes, previous.get(f"roleplay_{label}"))
            if assignment is not None:
                pending.append(assignment)
        pending.sort(key=lambda group: -len(group.votes))
        with ThreadPoolExecutor(
            max_workers=resolve_uzi_llm_worker_count(self.provider, len(pending), ceiling=5),
            thread_name_prefix="uzi-roleplay",
        ) as pool:
            futures = {
                submit_uzi_stage(
                    pool,
                    _evaluate_batch,
                    self.provider,
                    system_prompt=self.system_prompt,
                    group_label=group.label,
                    user_prompt=group.prompt,
                    research_profile=self.profile,
                ): group
                for group in pending
            }
            for future in as_completed(futures):
                if cancellation is not None and cancellation.is_set():
                    for task in futures:
                        task.cancel()
                    raise RuntimeError("deep_agent_roleplay_cancelled")
                self._collect(future, futures[future])

    def finish(
        self, result: dict[str, object], votes: list[dict[str, object]], expected_ids: set[str]
    ) -> dict[str, object]:
        overrides = {
            vote.investor_id: vote.model_dump(mode="json")
            for batch in self.completed
            for vote in batch.votes
        }
        if self.errors or overrides.keys() != expected_ids:
            missing = sorted(expected_ids - overrides.keys())
            extra = sorted(overrides.keys() - expected_ids)
            if missing:
                self.errors.append("missing_investor_ids:" + ",".join(missing))
            if extra:
                self.errors.append("unexpected_investor_ids:" + ",".join(extra))
            return _roleplay_gap(
                result,
                status="incomplete",
                errors=self.errors,
                group_count=self.group_count,
                completed_group_count=len(self.completed),
                failure_records=self.failures,
            )
        for vote in votes:
            _apply_override(vote, overrides[str(vote.get("investor_id") or "")])
        result["votes"] = votes
        result["per_investor_override"] = overrides
        result["roleplay"] = {
            "required": True,
            "status": "completed",
            "agent_reviewed": True,
            "source_commit": LATEST_UZI_SOURCE_COMMIT,
            "group_count": self.group_count,
            "completed_group_count": len(self.completed),
            "errors": [],
        }
        result["rule_mode"] = "uzi_rule_reference_plus_agent_roleplay"
        result["quality_status"] = "available" if result.get("evaluated_rule_count") else "degraded"
        result["data_gap"] = [
            gap
            for gap in _parse_panel_list(result.get("data_gap"))
            if gap not in {"agent_roleplay_required", "deep_agent_roleplay_required"}
        ]
        _recompute_panel_aggregates(result, votes)
        return result


def _parse_panel_list(value: object) -> list[object]:
    return list(cast(Iterable[object], value or []))


def _apply_override(vote: dict[str, object], override: dict[str, object]) -> None:
    original_rule_signal = vote.get("signal")
    original_abstention_category = vote.get("abstention_category")
    original_skip_reason = vote.get("skip_reason")
    original_required_evidence = vote.get("required_evidence")
    vote["original_rule_signal"] = original_rule_signal
    vote["original_rule_score"] = vote.get("score")
    if override["signal"] == "skip":
        if (
            not override["abstention_category"]
            and original_rule_signal == "skip"
            and original_abstention_category in _ABSTENTION_CATEGORIES
        ):
            override["abstention_category"] = original_abstention_category
        if not override["skip_reason"]:
            if original_rule_signal == "skip" and str(original_skip_reason or "").strip():
                override["skip_reason"] = str(original_skip_reason).strip()
            else:
                fallback_reason = str(override["headline"] or override["reasoning"] or "").strip()
                override["skip_reason"] = fallback_reason or None
        if (
            override["required_evidence"] is None
            and original_rule_signal == "skip"
            and original_required_evidence is not None
        ):
            override["required_evidence"] = deepcopy(original_required_evidence)
    for key in (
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
        value = override[key]
        if value is not None:
            vote[key] = value
    if override["signal"] == "skip":
        vote["score"] = None
    vote["agent_roleplay_applied"] = True
    vote["override_rule_engine"] = bool(override["override_rule_engine"])
    vote["override_reason"] = override["override_reason"]
    vote["roleplay_source"] = "agent_os_llm"


def apply_deep_agent_roleplay(
    panel: dict[str, object],
    *,
    features: dict[str, object],
    llm_provider: object | None,
    cancellation: Event | None = None,
    required: bool | None = None,
    previous_failures: Sequence[Mapping[str, object]] | None = None,
    research_context: dict[str, object] | None = None,
    raw: dict[str, object] | None = None,
    progress_callback: object = None,
) -> dict[str, object]:
    """Apply all-or-nothing Agent role-play overrides to a UZI panel.

    ``required=None`` preserves the profile-native compatibility behavior
    (Deep only).  Cognitrade's full Agent OS path passes ``required=True`` for
    Lite, Medium and Deep, matching the interactive SKILL.md hard gate.
    """

    result = deepcopy(panel)
    profile = str(result.get("profile") or "deep").strip().lower()
    roleplay_required = profile == "deep" if required is None else bool(required)
    if not roleplay_required:
        result["roleplay"] = {
            "required": False,
            "status": "not_requested",
            "agent_reviewed": False,
            "source_commit": LATEST_UZI_SOURCE_COMMIT,
            "group_count": 0,
            "completed_group_count": 0,
            "errors": [],
        }
        result["per_investor_override"] = {}
        return result

    votes = _parse_votes(result.get("votes"))
    expected_ids = set(filter(None, _assigned_ids(votes)))
    # External parse-only providers may omit availability and runtime settings.
    provider_available = llm_provider is not None and bool(getattr(llm_provider, "available", True))
    if not provider_available:
        return _roleplay_gap(
            result,
            status="required_but_unavailable",
            errors=["agent_os_llm_provider_unavailable"],
            group_count=len(_nonempty_batches(votes)),
        )

    snapshot_json = json.dumps(
        build_prompt_features(features), ensure_ascii=False, sort_keys=True, separators=(",", ":")
    )
    system_prompt = _system_prompt(snapshot_json, research_context=research_context, raw=raw)
    batches = _nonempty_batches(votes)
    previous = (
        {row["stage"]: row for row in previous_failures if row.get("stage")}
        if previous_failures
        else {}
    )
    review = _RoleplayReview(llm_provider, profile, system_prompt, len(batches), progress_callback)
    review.evaluate(batches, previous, cancellation)
    return review.finish(result, votes, expected_ids)


def _evaluate_batch(
    provider: object,
    *,
    system_prompt: str,
    group_label: str,
    user_prompt: str,
    research_profile: str,
) -> AgentRoleplayBatch:
    batch: AgentRoleplayBatch = parse_uzi_structured(
        provider,
        system_prompt=system_prompt,
        user_prompt=user_prompt,
        schema=AgentRoleplayBatch,
        temperature=0.1,
        research_profile=research_profile,
        uzi_stage=f"roleplay_{group_label}",
    )
    return batch


def _batch_user_prompt(
    group_label: str,
    votes: list[dict[str, object]],
    *,
    include_assignment: bool = True,
) -> str:
    persona_blocks = []
    rule_reference = []
    for vote in votes:
        persona_blocks.append(load_persona(vote).prompt_block())
        rule_reference.append(
            {
                "investor_id": vote.get("investor_id"),
                "rule_signal": vote.get("signal"),
                "rule_score": vote.get("score"),
                "rule_abstention_category": vote.get("abstention_category"),
                "rule_skip_reason": vote.get("skip_reason"),
                "rule_required_evidence": vote.get("required_evidence"),
                "pass_rules": vote.get("pass_rules") or vote.get("pass"),
                "fail_rules": vote.get("fail_rules") or vote.get("fail"),
                "skipped_rule_count": vote.get("skipped_rule_count"),
                "rule_reasoning": vote.get("reasoning"),
            }
        )
    assignment = ""
    if include_assignment:
        assignment = prompts.TEMPLATES["roleplay_assignment"].format(
            assignment=json.dumps(
                {
                    "group": group_label.split("·", 1)[0].strip(),
                    "required_investor_ids": [str(vote["investor_id"]) for vote in votes],
                    "required_investor_count": len(votes),
                },
                ensure_ascii=False,
                sort_keys=True,
                separators=(",", ":"),
            ),
        )
    return prompts.TEMPLATES["roleplay_user"].format(
        group=group_label,
        assignment=assignment,
        personas="\n\n".join(persona_blocks),
        context=json.dumps(
            pinned_persona_context([str(row.get("investor_id") or "") for row in votes]),
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
        ),
        rules=json.dumps(rule_reference, ensure_ascii=False, sort_keys=True),
    )


def _system_prompt(
    snapshot_json: str,
    *,
    research_context: dict[str, object] | None = None,
    raw: dict[str, object] | None = None,
) -> str:
    research_prompt = ""
    if research_context:
        research_prompt = prompts.TEMPLATES["roleplay_research"].format(
            research=json.dumps(
                research_context,
                ensure_ascii=False,
                sort_keys=True,
                separators=(",", ":"),
            ),
        )
    raw_prompt = (
        (
            prompts.TEMPLATES["roleplay_raw"].format(
                raw=json.dumps(
                    roleplay_raw_summary(raw),
                    ensure_ascii=False,
                    sort_keys=True,
                    separators=(",", ":"),
                ),
            )
        )
        if raw is not None
        else ""
    )
    return prompts.TEMPLATES["roleplay_system"].format(
        commit=LATEST_UZI_SOURCE_COMMIT,
        protocol=native_agent_protocol("roleplay"),
        research=research_prompt,
        raw=raw_prompt,
        snapshot=snapshot_json,
    )


def _roleplay_stage_cache_path(
    provider: object,
    *,
    profile: str,
    group_label: str,
    system_prompt: str,
    user_prompt: str,
) -> Path | None:
    # External providers can omit disk cache settings and model metadata.
    settings = getattr(provider, "settings", None)
    workspace_root = getattr(settings, "workspace_root", None)
    if workspace_root is None:
        return None
    identity = {
        "schema_version": _ROLEPLAY_STAGE_CACHE_SCHEMA_VERSION,
        "uzi_source_commit": LATEST_UZI_SOURCE_COMMIT,
        "profile": profile,
        "group_label": group_label,
        "model_provider": str(getattr(settings, "provider_name", "")),
        "model": str(getattr(settings, "default_model", "")),
        "system_prompt": system_prompt,
        "user_prompt": user_prompt,
    }
    digest = sha256(
        json.dumps(
            identity,
            ensure_ascii=False,
            separators=(",", ":"),
            sort_keys=True,
        ).encode("utf-8")
    ).hexdigest()
    return Path(workspace_root) / "cache" / "uzi_roleplay_stages" / f"{digest}.json"


def _load_roleplay_stage_cache(path: Path | None) -> AgentRoleplayBatch | None:
    if path is None or not path.exists():
        return None
    try:
        envelope = json.loads(path.read_text(encoding="utf-8"))
        if envelope.get("schema_version") != _ROLEPLAY_STAGE_CACHE_SCHEMA_VERSION:
            return None
        return AgentRoleplayBatch.model_validate(envelope.get("payload"))
    except (
        OSError,
        ValueError,
        TypeError,
        AttributeError,
        RecursionError,
    ) as exc:  # Unreadable or malformed stage records cannot supply an assigned role.
        _discard_roleplay_stage_cache(path, exc)
        return None


def _load_legacy_assignment_cache(
    path: Path | None,
    label: str,
    votes: list[dict[str, object]],
) -> AgentRoleplayBatch | None:
    """Read-only compatibility for the pre-assignment prompt, not any old cache."""
    if path is None or not path.is_file():
        return None
    try:
        envelope = json.loads(path.read_text(encoding="utf-8"))
        if envelope.get("schema_version") != _ROLEPLAY_STAGE_CACHE_SCHEMA_VERSION:
            return None
        batch = AgentRoleplayBatch.model_validate(envelope.get("payload"))
        validate_batch_members(
            batch,
            _assigned_ids(votes),
            expected_group_label=label,
        )
        return batch
    except (OSError, ValueError, TypeError) as exc:
        # A legacy cache miss can only be repaired by obtaining the current assignment.
        _LOGGER.warning("Invalid legacy roleplay assignment: %s", type(exc).__name__)
    return None


def _discard_roleplay_stage_cache(path: Path | None, exc: Exception) -> None:
    _LOGGER.warning(
        "Ignoring invalid UZI roleplay stage cache: path=%s error=%s:%s",
        path,
        exc.__class__.__name__,
        str(exc)[:300],
    )
    if path is None:
        return
    try:
        path.unlink(missing_ok=True)
    except OSError as cleanup_error:
        record_runtime_failure("uzi.roleplay_cache_cleanup", cleanup_error)


def _write_roleplay_stage_cache(
    path: Path | None,
    payload: AgentRoleplayBatch,
) -> None:
    if path is None:
        return
    envelope = {
        "schema_version": _ROLEPLAY_STAGE_CACHE_SCHEMA_VERSION,
        "payload": payload.model_dump(mode="json"),
    }
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        temporary = path.with_name(f".{path.name}.{get_ident()}.tmp")
        temporary.write_text(
            json.dumps(envelope, ensure_ascii=False, separators=(",", ":")),
            encoding="utf-8",
        )
        temporary.replace(path)
    except OSError as exc:
        _LOGGER.warning(
            "Unable to persist UZI roleplay stage cache: path=%s error=%s:%s",
            path,
            exc.__class__.__name__,
            str(exc)[:300],
        )


def build_prompt_features(features: dict[str, object]) -> dict[str, object]:
    """Keep every normalized scalar plus compact evidence context."""

    from domain_packs.finance_ashare.subagents.uzi_input_views import (
        PROMPT_EVIDENCE_VIEW_VERSION,
        compact_evidence_view,
    )

    notices: list[dict[str, object]] = []
    result: dict[str, object] = compact_evidence_view(
        features,
        max_sequence_items=10,
        max_text_chars=500,
        truncations=notices,
        preserve_sequences_at=frozenset(
            {"available_fields", "data_gap", "feature_derivations", "assumptions"}
        ),
    )
    result["_prompt_view"] = {
        "version": PROMPT_EVIDENCE_VIEW_VERSION,
        "truncations": notices,
        "omission_semantics": "__uzi_prompt_omitted__ means outside this view, not missing source data; never cite it as a fact",
    }
    return result


def compact_mapping(value: dict[str, object], *, depth: int = 0) -> dict[str, object]:
    from domain_packs.finance_ashare.subagents.uzi_input_views import (
        compact_evidence_view,
    )

    result: dict[str, object] = compact_evidence_view(value, max_sequence_items=10, max_text_chars=500)
    return result


def _nonempty_batches(votes: list[dict[str, object]]) -> list[tuple[str, list[dict[str, object]]]]:
    result: list[tuple[str, list[dict[str, object]]]] = []
    for label, groups in _GROUP_BATCHES:
        rows = [row for row in votes if str(row.get("school") or row.get("group") or "") in groups]
        if rows:
            result.append((label, rows))
    return result


def validate_batch_members(
    batch: AgentRoleplayBatch,
    expected_ids: list[str],
    *,
    expected_group_label: str | None = None,
) -> None:
    actual_ids = [vote.investor_id for vote in batch.votes]
    if batch.group_label.strip() == "":
        raise ValueError("group_label is empty")
    if expected_group_label is not None and not _equivalent_group_label(
        batch.group_label,
        expected_group_label,
    ):
        raise ValueError(
            f"group label mismatch; expected={expected_group_label!r}; actual={batch.group_label!r}"
        )
    if len(actual_ids) != len(set(actual_ids)):
        raise ValueError("duplicate investor_id in roleplay batch")
    if set(actual_ids) != set(expected_ids):
        raise ValueError(
            f"batch membership mismatch; missing={sorted(set(expected_ids) - set(actual_ids))}; "
            f"extra={sorted(set(actual_ids) - set(expected_ids))}"
        )


def _equivalent_group_label(actual: str, expected: str) -> bool:
    """Accept the canonical label or its exact group-code prefix.

    The prose after ``·`` is display metadata. Membership remains strictly
    checked below, so an LLM returning ``G+H+I`` instead of the full Chinese
    label cannot change which investors were evaluated.
    """

    normalized_actual = re.sub(r"\s+", "", actual.strip())
    normalized_expected = re.sub(r"\s+", "", expected.strip())
    if normalized_actual == normalized_expected:
        return True
    expected_code = normalized_expected.split("·", 1)[0]
    actual_code = normalized_actual.split("·", 1)[0]
    return bool(actual_code) and actual_code == expected_code


def _roleplay_gap(
    result: dict[str, object],
    *,
    status: str,
    errors: list[str],
    group_count: int,
    completed_group_count: int = 0,
    failure_records: list[dict[str, object]] | None = None,
) -> dict[str, object]:
    gaps = _parse_panel_list(result.get("data_gap"))
    if "agent_roleplay_required" not in gaps:
        gaps.append("agent_roleplay_required")
    result["quality_status"] = "data_gap"
    result["data_gap"] = gaps
    result["per_investor_override"] = {}
    result["roleplay"] = {
        "required": True,
        "status": status,
        "agent_reviewed": False,
        "source_commit": LATEST_UZI_SOURCE_COMMIT,
        "group_count": group_count,
        "completed_group_count": completed_group_count,
        "errors": errors,
        "failure_records": failure_records.copy() if failure_records is not None else [],
    }
    result["risk_flags"] = list(
        dict.fromkeys([*_parse_panel_list(result.get("risk_flags")), "agent_roleplay_incomplete"])
    )
    return result


def _recompute_panel_aggregates(result: dict[str, object], votes: list[dict[str, object]]) -> None:
    result["distribution"] = dict(Counter(str(row.get("signal") or "neutral") for row in votes))
    active = [row for row in votes if row.get("signal") != "skip"]
    scores = [float(cast(float | str, row["score"])) for row in active if row.get("score") is not None]
    result["average_score"] = round(sum(scores) / len(scores), 2) if scores else None
    result["skipped_seat_count"] = sum(row.get("signal") == "skip" for row in votes)
    result["disagreement"] = {
        "exists": len({str(row.get("signal") or "") for row in active}) > 1,
        "summary": "完整 Agent 角色评审对同一冻结证据形成不同方法论判断。"
        if active
        else "没有足够证据形成 Agent 判断。",
    }
    result["confidence"] = (
        round(
            sum(float(cast(float | str, row.get("confidence") or 0.0)) for row in active) / len(active),
            4,
        )
        if active
        else 0.0
    )


def _native_roleplay_votes(panel: Mapping[str, object], school: str | None) -> list[dict[str, object]]:
    selected_school = str(school or "").strip().upper()
    return [
        row
        for row in _parse_votes(panel.get("investors"))
        if (not selected_school or str(row.get("school") or row.get("group") or "") == selected_school)
    ]


def native_roleplay_group_count(panel: Mapping[str, object], *, school: str | None = None) -> int:
    return len(_nonempty_batches(_native_roleplay_votes(panel, school)))


def build_native_panel_overrides(
    panel: dict[str, object],
    *,
    features: dict[str, object],
    llm_provider: object | None,
    cancellation: Event | None = None,
    school: str | None = None,
    profile: str = "deep",
    required: bool | None = None,
    previous_failures: Sequence[Mapping[str, object]] | None = None,
    research_context: dict[str, object] | None = None,
    raw: dict[str, object] | None = None,
    progress_callback: object = None,
) -> dict[str, object]:
    """Generate Agent OS overrides for the exact upstream ``investors`` list.

    UZI's pure rule engine calls the rows ``investors`` while the earlier
    Cognitrade adapter called them ``votes``.  This bridge changes only that
    transport key: persona files, frozen evidence, five parallel role-play
    groups and the all-or-nothing membership gate remain identical.
    """

    native = deepcopy(panel)
    native["profile"] = profile
    native["votes"] = deepcopy(_native_roleplay_votes(native, school))
    evaluated = apply_deep_agent_roleplay(
        native,
        features=features,
        llm_provider=llm_provider,
        cancellation=cancellation,
        required=required,
        previous_failures=previous_failures,
        research_context=research_context,
        raw=raw,
        progress_callback=progress_callback,
    )
    return {
        "per_investor_override": dict(cast(Mapping[str, object], evaluated["per_investor_override"])),
        "roleplay": dict(cast(Mapping[str, object], evaluated["roleplay"])),
        "data_gap": _parse_panel_list(evaluated.get("data_gap")),
        "risk_flags": _parse_panel_list(evaluated.get("risk_flags")),
    }


__all__ = [
    "LATEST_UZI_SOURCE_COMMIT",
    "AgentRoleplayBatch",
    "AgentRoleplayVote",
    "apply_deep_agent_roleplay",
    "build_native_panel_overrides",
    "build_prompt_features",
    "compact_mapping",
    "load_persona",
    "validate_batch_members",
]
