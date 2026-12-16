from __future__ import annotations

import json
import logging
import re
from collections.abc import Callable, Mapping, Sequence
from copy import deepcopy
from hashlib import sha256
from pathlib import Path
from threading import get_ident
from typing import (
    Any,
    cast,
)

from pydantic import BaseModel

from domain_packs.finance_ashare import prompt_templates as prompts
from domain_packs.finance_ashare.subagents.runtime_inputs import (
    parse_records,
    parse_section,
    parse_values,
)
from domain_packs.finance_ashare.subagents.uzi_analysis_payloads import ProgressCallback
from domain_packs.finance_ashare.subagents.uzi_llm_support import (
    EXHAUSTED_MODEL_FAILURES,
    UziStageFailures,
    check_uzi_request_control,
    model_failure_kind,
    model_failure_record,
    parse_uzi_structured,
    resolve_uzi_llm_request_timeout,
    with_uzi_request_control,
)
from domain_packs.finance_ashare.subagents.uzi_native_agent_protocol import (
    native_agent_protocol,
)
from domain_packs.finance_ashare.subagents.uzi_recovery import (
    recovery_content_hash,
    repairable_output_failures,
)
from domain_packs.finance_ashare.subagents.uzi_skill_completion import (
    NativeWarningAcknowledgements,
    pending_native_warnings,
)
from domain_packs.finance_ashare.vendor.uzi_3_9_2.runtime import (
    UZI_SOURCE_COMMIT,
)
from research_system.configuration.settings import Settings
from research_system.runtime.event_store import record_runtime_failure
from research_system.runtime.providers.codex_provider import CodexProvider
from research_system.runtime.providers.errors import LLMProviderError

_STAGE_ERRORS = (
    LLMProviderError,
    OSError,
    RuntimeError,
    ValueError,
    TypeError,
    LookupError,
)
_LOGGER = logging.getLogger("uvicorn.error")
_AGENT_STAGE_CACHE_SCHEMA_VERSION = "uzi-3.9.4-agent-stage-v2-native-gates"


def safe_error_detail(exc: Exception) -> str:
    detail = str(exc).strip() or "no_detail"
    detail = re.sub(
        r"(?i)(api[_-]?key|authorization|bearer|token|cookie)(\s*[:=]\s*)[^\s,;]+",
        r"\1\2<redacted>",
        detail,
    )
    return detail[:600]


def agent_failure_kind(exc: Exception) -> str:
    return model_failure_kind(exc)


def compact_json(value: object) -> str:
    return json.dumps(
        value,
        ensure_ascii=False,
        separators=(",", ":"),
        sort_keys=isinstance(value, dict),
    )


def _provider_settings(provider: object) -> object:
    if isinstance(provider, CodexProvider):
        return provider.settings
    # The request control proxy forwards optional settings from an injected provider.
    return getattr(provider, "settings", None)


def provider_available(provider: object) -> bool:
    if isinstance(provider, CodexProvider):
        return provider.available
    # A parse-only provider has no explicit availability flag.
    return provider is not None and bool(getattr(provider, "available", True))


def resolve_analysis_reasoning_effort(provider: object, profile: str) -> str:
    default_effort = prompts.PROFILE_REASONING_EFFORT[profile]
    if profile == "medium":
        settings = _provider_settings(provider)
        # External settings can omit the per-profile reasoning override.
        value = (
            settings.uzi_medium_analysis_reasoning_effort
            if isinstance(settings, Settings)
            else getattr(
                settings, "uzi_medium_analysis_reasoning_effort", default_effort
            )
        )
        configured = str(value or "").strip().lower()
        if configured in {"minimal", "low", "medium", "high", "xhigh", "max"}:
            return configured
    return default_effort


def agent_stage_cache_path(
    llm_provider: object,
    *,
    profile: str,
    stage: str,
    system_prompt: str,
) -> Path | None:
    settings = _provider_settings(llm_provider)
    # Standalone providers can disable persistent stage caching by omitting their workspace.
    workspace_root = (
        settings.workspace_root
        if isinstance(settings, Settings)
        else getattr(settings, "workspace_root", None)
    )
    if workspace_root is None:
        return None
    identity = {
        "schema_version": _AGENT_STAGE_CACHE_SCHEMA_VERSION,
        "uzi_source_commit": UZI_SOURCE_COMMIT,
        "profile": profile,
        "stage": stage,
        "model_provider": str(
            settings.provider_name
            if isinstance(settings, Settings)
            else getattr(settings, "provider_name", "")
        ),
        "model": str(
            settings.default_model
            if isinstance(settings, Settings)
            else getattr(settings, "default_model", "")
        ),
        "system_prompt": system_prompt,
    }
    digest = sha256(compact_json(identity).encode("utf-8")).hexdigest()
    return Path(workspace_root) / "cache" / "uzi_agent_stages" / f"{digest}.json"


def load_agent_stage_cache(
    path: Path | None,
    *,
    schema: type[BaseModel],
) -> BaseModel | None:
    if path is None or not path.exists():
        return None
    try:
        envelope = json.loads(path.read_text(encoding="utf-8"))
        if envelope.get("schema_version") != _AGENT_STAGE_CACHE_SCHEMA_VERSION:
            return None
        parsed = schema.model_validate(envelope.get("payload"))
    except (
        OSError,
        ValueError,
        TypeError,
        AttributeError,
        RecursionError,
    ) as exc:  # Only unreadable or malformed model records are invalidated.
        _LOGGER.warning(
            "Ignoring invalid UZI agent stage cache: path=%s error=%s:%s",
            path,
            exc.__class__.__name__,
            safe_error_detail(exc),
        )
        try:
            path.unlink(missing_ok=True)
        except OSError as cleanup_error:
            record_runtime_failure("uzi.invalid_cache_cleanup", cleanup_error)
        return None
    else:
        return parsed


def write_agent_stage_cache(path: Path | None, payload: BaseModel) -> None:
    if path is None:
        return
    envelope = {
        "schema_version": _AGENT_STAGE_CACHE_SCHEMA_VERSION,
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
            "Unable to persist UZI agent stage cache: path=%s error=%s:%s",
            path,
            exc.__class__.__name__,
            safe_error_detail(exc),
        )


def notify_stage_cache_hit(
    progress_callback: ProgressCallback | None,
    *,
    symbol: str,
    profile: str,
    stage: str,
    stage_index: int,
    stage_total: int,
    analysis_cycle: int,
) -> None:
    _LOGGER.info(
        "UZI agent analysis stage cache hit: symbol=%s profile=%s stage=%s",
        symbol,
        profile,
        stage,
    )
    notify_progress(
        progress_callback,
        current_action=f"UZI 第 {analysis_cycle} 轮：已读取缓存阶段 {stage}，正在重新校验",
        next_action="校验结构化输出与冻结证据路径",
        stage_phase="cache_loaded",
        stage=stage,
        stage_index=stage_index,
        stage_total=stage_total,
        cycle=analysis_cycle,
        cache_hit=True,
        cache_reason="content_profile_source_prompt_match",
    )


def parse_agent_stage(
    llm_provider: object,
    *,
    stage: str,
    symbol: str,
    profile: str,
    clock: Callable[[], float],
    progress_callback: ProgressCallback | None = None,
    stage_index: int | None = None,
    stage_total: int | None = None,
    analysis_cycle: int = 1,
    **kwargs: Any,
) -> Any:
    started_at = clock()
    _LOGGER.info(
        "UZI agent analysis stage started: symbol=%s profile=%s stage=%s prompt_chars=%s",
        symbol,
        profile,
        stage,
        len(str(kwargs.get("system_prompt") or ""))
        + len(str(kwargs.get("user_prompt") or "")),
    )
    progress = {
        "stage": stage,
        "stage_index": stage_index,
        "stage_total": stage_total,
        "cycle": analysis_cycle,
    }
    notify_progress(
        progress_callback,
        current_action=f"UZI 第 {analysis_cycle} 轮：正在生成 {stage}",
        next_action="校验结构化输出与冻结证据路径",
        stage_phase="generating",
        **progress,
    )
    try:
        result = parse_uzi_structured(
            llm_provider,
            research_profile=profile,
            uzi_stage=stage,
            **kwargs,
        )
    except _STAGE_ERRORS as exc:
        _LOGGER.warning(
            "UZI agent analysis stage failed: symbol=%s profile=%s stage=%s elapsed=%.1fs error=%s:%s",
            symbol,
            profile,
            stage,
            clock() - started_at,
            exc.__class__.__name__,
            safe_error_detail(exc),
        )
        notify_progress(
            progress_callback,
            current_action=f"UZI 第 {analysis_cycle} 轮阶段 {stage} 失败，正在进入恢复判定",
            next_action="按 suggested_fix 重算或停在质量门",
            stage_phase="failed",
            **progress,
        )
        raise UziStageFailures([model_failure_record(exc, stage=stage)]) from exc
    _LOGGER.info(
        "UZI agent analysis stage completed: symbol=%s profile=%s stage=%s elapsed=%.1fs",
        symbol,
        profile,
        stage,
        clock() - started_at,
    )
    notify_progress(
        progress_callback,
        current_action=f"UZI 第 {analysis_cycle} 轮模型已返回 {stage}，正在校验",
        next_action="校验结构化输出与冻结证据路径",
        stage_phase="received",
        **progress,
    )
    return result


def notify_progress(
    progress_callback: ProgressCallback | None, **payload: object
) -> None:
    if callable(progress_callback):
        progress_callback(payload)


def resolve_portfolio_stock_concurrency(
    provider: object,
    symbol_count: int,
) -> int:
    """Resolve bounded symbol-level concurrency for multi-stock UZI runs."""

    settings = _provider_settings(provider)
    # External providers without a stock limit have always run serially.
    configured = (
        settings.uzi_portfolio_stock_concurrency
        if isinstance(settings, Settings)
        else getattr(settings, "uzi_portfolio_stock_concurrency", 1)
    )
    try:
        limit = int(configured)
    except (TypeError, ValueError) as exc:
        record_runtime_failure("uzi.portfolio_concurrency", exc)
        limit = 1
    return max(1, min(symbol_count or 1, max(limit, 1), 5))


def review_feedback_for_agent_stage(
    rows: Sequence[object],
    *,
    stage: str,
    dimension_keys: tuple[str, ...] = (),
    zone_name: str | None = None,
    stage_id: str | None = None,
) -> list[dict[str, object]]:
    """Route self-review failures only to the stage that can repair them."""

    selected: list[dict[str, object]] = []
    usable = parse_records(rows)
    has_scoped_failures = any(
        re.fullmatch(
            r"dimensions_\d+_\d+|narrative_core|buy_zone_(?:value|growth|technical|youzi)|(?:qualitative|roleplay)_.+",
            str(failure.get("stage") or ""),
        )
        for row in usable
        for failure in failure_records(row)
    )
    for row in usable:
        if row.get("category") == "data":
            # Native checks inspect fixed raw data, not Agent commentary.
            # Keep the critical intact and repair it through a new Manifest.
            continue
        failures = failure_records(row)
        if failures:
            target = stage_id or (
                "narrative_core" if stage == "narrative" else f"buy_zone_{zone_name}"
            )
            matching = [
                failure for failure in failures if failure.get("stage") == target
            ]
            if matching:
                selected.append({**row, "failure_records": matching})
            elif any(failure.get("stage") == "agent_analysis" for failure in failures):
                selected.append(dict(row))  # Compatibility for unscoped failures.
            continue
        if has_scoped_failures and _missing_aggregate_consequence(row):
            # Keep this native/host critical in self_review. Only its recovery
            # routing is derivative: one failed slice prevents the aggregate
            # file, but does not invalidate all other successful stage caches.
            continue
        if _matches_feedback(row, stage, dimension_keys, zone_name):
            selected.append(dict(row))
    return selected


def failure_records(row: Mapping[str, object]) -> list[dict[str, object]]:
    return cast(list[dict[str, object]], parse_values(row.get("failure_records")))


def _matches_feedback(
    row: dict[str, object],
    stage: str,
    dimension_keys: tuple[str, ...],
    zone_name: str | None,
) -> bool:
    dim = str(row.get("dim") or row.get("field") or "")
    haystack = " ".join(
        str(row.get(key) or "")
        for key in ("dim", "field", "issue", "evidence", "suggested_fix")
    ).lower()
    generic = dim in {"agent_analysis", "(root)"}
    include = False
    if stage == "dimensions":
        include = generic or any(
            dim == key
            or dim.startswith(f"dim_commentary.{key}")
            or key.lower() in haystack
            for key in dimension_keys
        )
    elif stage == "narrative":
        include = generic or any(
            marker in dim
            for marker in (
                "panel_insights",
                "great_divide_override",
                "narrative_override.core_conclusion",
                "narrative_override.risks",
            )
        )
    elif stage == "buy_zone":
        include = generic or (
            "buy_zones" in dim and (zone_name is None or zone_name in dim)
        )
    return include


def _missing_aggregate_consequence(row: dict[str, object]) -> bool:
    if row.get("dim") != "agent_analysis":
        return False
    evidence = str(row.get("evidence") or "")
    if evidence == "agent_reviewed!=true":
        return True  # Host's explicit aggregate-presence consequence.
    if row.get("category") != "self-check":
        return False
    issue = str(row.get("issue") or "")
    return (
        issue.startswith("agent_analysis.json 不存在") and evidence == "file not found"
    ) or (
        issue == "agent_analysis.agent_reviewed != True"
        and evidence.startswith("agent_reviewed=")
    )


def raise_exhausted_stage(rows: list[dict[str, object]], stage: str) -> None:
    failures = [
        failure
        for row in rows
        for failure in failure_records(row)
        if failure.get("stage") == stage
        and failure.get("kind") in EXHAUSTED_MODEL_FAILURES
    ]
    if failures:
        raise UziStageFailures(failures)


def _warning_system_prompt(
    input_hash: str, agent_analysis: dict[str, object], pending: list[dict[str, object]]
) -> str:
    return prompts.TEMPLATES["warnings_system"].format(
        protocol=native_agent_protocol("warning_review"),
        input_hash=input_hash,
        content_hash=recovery_content_hash(agent_analysis),
        warnings=compact_json(
            [{"issue_index": index, **row} for index, row in enumerate(pending)]
        ),
        disclosures=compact_json(
            parse_section(agent_analysis.get("data_gap_acknowledged"))
        ),
    )


def _retry_warning(
    exc: ValueError | UziStageFailures, payload: object, seen: set[str], attempt: int
) -> None:
    failure_records = (
        exc.failures
        if isinstance(exc, UziStageFailures)
        else [model_failure_record(exc, stage="native_warning_review")]
    )
    state = recovery_content_hash(
        payload.model_dump()
        if isinstance(payload, BaseModel)
        else payload
        if payload is not None
        else failure_records
    )
    if state in seen or attempt == 2:
        raise UziStageFailures(failure_records) from exc
    seen.add(state)


def acknowledge_native_warnings(
    agent_analysis: dict[str, object],
    native_review: dict[str, object],
    *,
    clock: Callable[[], float],
    llm_provider: object,
    symbol: str,
    profile: str,
    input_hash: str,
    progress_callback: ProgressCallback | None = None,
    analysis_cycle: int = 1,
) -> dict[str, object]:
    """Execute the SKILL's explicit-warning-reason option, not automatic ack.

    Only this small affected stage runs. Source repair needs a new Manifest;
    scores, analysis, fixed inputs and the original CHECKS remain unchanged.
    """
    result = deepcopy(agent_analysis)
    pending = pending_native_warnings(native_review, result)
    if not pending:
        return result
    provider = _warning_provider(llm_provider, profile, progress_callback, clock)
    system_prompt = _warning_system_prompt(input_hash, agent_analysis, pending)
    return _collect_warning_reasons(
        provider,
        system_prompt,
        symbol,
        profile,
        pending,
        result,
        progress_callback,
        analysis_cycle,
        clock,
    )


def _warning_provider(
    llm_provider: object,
    profile: str,
    progress_callback: ProgressCallback | None,
    clock: Callable[[], float],
) -> Any:
    timeout = resolve_uzi_llm_request_timeout(
        llm_provider, research_profile=profile, uzi_stage="native_warning_review"
    )
    provider = with_uzi_request_control(
        llm_provider,
        deadline_at=clock() + 2 * timeout,
        progress_callback=progress_callback,
    )
    check_uzi_request_control(provider._uzi_cancellation, provider._uzi_deadline_at)
    return provider


def _collect_warning_reasons(
    provider: Any,
    system_prompt: str,
    symbol: str,
    profile: str,
    pending: list[dict[str, object]],
    result: dict[str, object],
    progress_callback: ProgressCallback | None,
    analysis_cycle: int,
    clock: Callable[[], float],
) -> dict[str, object]:
    user_prompt = prompts.TEMPLATES["warnings_user"]
    cache_path = agent_stage_cache_path(
        provider,
        profile=profile,
        stage="native_warning_review",
        system_prompt=system_prompt,
    )
    seen: set[str] = set()
    for attempt in range(3):
        check_uzi_request_control(provider._uzi_cancellation, provider._uzi_deadline_at)
        payload = (
            load_agent_stage_cache(cache_path, schema=NativeWarningAcknowledgements)
            if attempt == 0
            else None
        )
        cached = payload is not None
        try:
            if not cached:
                payload = parse_agent_stage(
                    provider,
                    clock=clock,
                    stage="native_warning_review",
                    symbol=symbol,
                    profile=profile,
                    system_prompt=system_prompt,
                    user_prompt=user_prompt,
                    schema=NativeWarningAcknowledgements,
                    temperature=0.1,
                    reasoning_effort=resolve_analysis_reasoning_effort(
                        provider, profile
                    ),
                    progress_callback=progress_callback,
                    analysis_cycle=analysis_cycle,
                )
            parsed = (
                payload
                if isinstance(payload, NativeWarningAcknowledgements)
                else NativeWarningAcknowledgements.model_validate(payload)
            )
            reasons = parsed.for_issues(pending)
        except (ValueError, UziStageFailures) as exc:
            if isinstance(exc, UziStageFailures) and not all(
                row.get("kind") == "agent_content_invalid" for row in exc.failures
            ):
                raise  # Provider/queue/transport budgets cannot be renewed as output repair.
            _retry_warning(exc, payload, seen, attempt)
            user_prompt += prompts.TEMPLATES["warnings_repair"]
            continue
        existing = result.get("review_acknowledged")
        result["review_acknowledged"] = {
            **(existing if isinstance(existing, dict) else {}),
            **reasons,
        }
        if not cached:
            write_agent_stage_cache(cache_path, parsed)
        notify_progress(
            progress_callback,
            stage="native_warning_review",
            stage_phase="validated",
            current_action="已逐条解释原生 warning，重新运行自审；warning 保持原样",
            cache_hit=cached,
            cache_reason="input_agent_native_issues_match" if cached else None,
        )
        return result
    raise AssertionError("bounded warning review must return or raise")


def agent_repairable(
    critical_rows: list[dict[str, object]],
    llm_provider: Any | None,
) -> bool:
    """Return true only when another Agent pass can materially address an issue."""

    if not provider_available(llm_provider):
        return False
    output_rows = [row for row in critical_rows if row.get("category") != "data"]
    recorded = [failure for row in output_rows for failure in failure_records(row)]
    if any(row.get("kind") == "llm_cancelled" for row in recorded):
        return False
    if any(
        row.get("kind") in {*EXHAUSTED_MODEL_FAILURES, "pipeline_failure"}
        for row in recorded
    ):
        # A mandatory dependency cannot finish in this invocation. Preserve
        # completed slices, but do not launch more waves doomed to hit the same
        # exhausted ledger. New explicit invocations have independent budgets.
        return False
    if repairable_output_failures(recorded):
        return True
    terminal_provider_failure = any(
        any(
            marker in str(row.get("evidence") or "")
            for marker in (
                "llm_transport_timeout",
                "llm_provider_unavailable",
                "llm_queue_timeout",
                "llm_stage_deadline",
            )
        )
        for row in critical_rows
    )
    if terminal_provider_failure:
        # The qualitative stage is downstream of agent_analysis.  When the
        # provider has already timed out or gone unavailable, its
        # ``not_requested`` critical is a consequence, not a new repair action.
        # Re-running the same request here only spends another full timeout.
        return False
    return any(_can_repair_output(row) for row in output_rows)


def _can_repair_output(row: Mapping[str, object]) -> bool:
    if row.get("failure_records") and not repairable_output_failures(
        failure_records(row)
    ):
        return False
    dim = str(row.get("dim") or "")
    # Missing citations can be repaired if frozen sources exist. Source gaps were checked above.
    if dim in {"qualitative_deep_dive", "agent_analysis", "panel"}:
        return True
    return str(row.get("category") or "") == "consistency" and "数据" not in str(
        row.get("issue") or ""
    )
