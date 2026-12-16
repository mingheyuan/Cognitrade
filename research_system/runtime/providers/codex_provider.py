"""Codex-only adapter preserving the Agent OS's orchestration contract."""
from __future__ import annotations

import asyncio
import json
import re
from threading import Event, local
from typing import Any, Protocol, TypeVar, cast

from pydantic import BaseModel, ValidationError

from research_system.configuration import Settings

from . import codex_transport
from .errors import LLMProviderError, LLMUnavailableError, StructuredOutputError
from .structured_output import strict_schema

SchemaT = TypeVar("SchemaT", bound=BaseModel)

_JSON_FENCE_RE = re.compile(r"```(?:json)?\s*\n?(.*?)```", re.IGNORECASE | re.DOTALL)


def _extract_json_candidates(text: str) -> list[str]:
    """Extract valid JSON object/array payloads from Markdown-fenced or prose-wrapped text.

    Used only as a transport fallback when raw ``model_validate_json`` fails with
    ``json_invalid``. Every extracted candidate still goes through the exact same
    strict Pydantic schema & validator pipeline.
    """
    candidates: list[str] = []
    seen: set[str] = set()

    def _add_if_valid_json(raw: str) -> None:
        trimmed = raw.strip()
        if not trimmed or trimmed in seen or not trimmed.startswith(("{", "[")):
            return
        try:
            parsed = json.loads(trimmed)
        except json.JSONDecodeError:
            return
        if isinstance(parsed, (dict, list)):
            seen.add(trimmed)
            candidates.append(trimmed)

    for match in _JSON_FENCE_RE.finditer(text):
        _add_if_valid_json(match.group(1))

    decoder = json.JSONDecoder()
    pos = 0
    length = len(text)
    decoded_spans: list[str] = []
    while pos < length:
        brace = text.find("{", pos)
        if brace == -1:
            break
        try:
            obj, end = decoder.raw_decode(text, brace)
        except json.JSONDecodeError:
            pos = brace + 1
            continue
        if isinstance(obj, dict):
            decoded_spans.append(text[brace:end].strip())
        pos = max(end, brace + 1)
    # Prefer the largest top-level JSON object when prose contains tiny inline dicts.
    for span in sorted(decoded_spans, key=len, reverse=True):
        if span not in seen:
            seen.add(span)
            candidates.append(span)
    return candidates


def _is_json_invalid_error(exc: ValidationError) -> bool:
    return any(err.get("type") == "json_invalid" for err in exc.errors())


class _ProviderSettings(Protocol):
    @property
    def llm_request_timeout_seconds(self) -> float: ...

    @property
    def default_model(self) -> str: ...

    @property
    def codex_reasoning_effort(self) -> str | None: ...


def _configured_model_provider(settings: _ProviderSettings) -> str:
    # Standalone clients may supply credentials without explicit routing.
    return settings.codex_model_provider if isinstance(settings, Settings) else cast(
        str, getattr(settings, "codex_model_provider", "openai")
    )


class CodexProvider:
    deterministic_core_routing = True
    supports_embeddings = False
    supports_frozen_reading = True

    def __init__(self, settings: _ProviderSettings) -> None:
        self.settings = settings
        self.request_timeout_seconds = float(settings.llm_request_timeout_seconds)
        self._calls = local()

    @property
    def available(self) -> bool:
        # Runtime presence is cheap; authentication is checked before every
        # turn and by explicit health, not a paid probe during application boot.
        settings = self.settings
        return settings.codex_enabled if isinstance(settings, Settings) else bool(
            getattr(settings, "codex_enabled", True)
        )

    @property
    def last_call_metadata(self) -> dict:
        # The thread-local receipt is created on the first call in each thread.
        return dict(getattr(self._calls, "metadata", {}))

    def health(self) -> dict:
        model_provider = _configured_model_provider(self.settings)
        return asyncio.run(asyncio.wait_for(codex_transport.health(model_provider=model_provider), timeout=20))

    async def execute_async(self, *, system_prompt: str, user_prompt: str,
                            output_schema: dict | None = None, timeout_seconds: float | None = None,
                            reasoning_effort: str | None = None, cancellation: Event | None = None,
                            deadline_at: float | None = None, frozen_corpus=None) -> dict:
        if not self.available:
            raise LLMUnavailableError("llm_provider_unavailable: codex_explicitly_disabled")
        model_provider = _configured_model_provider(self.settings)
        return await codex_transport.execute(model=self.settings.default_model,
            instructions=system_prompt, prompt=user_prompt, output_schema=output_schema,
            effort=reasoning_effort or self.settings.codex_reasoning_effort,
            timeout=self.request_timeout_seconds if timeout_seconds is None else float(timeout_seconds),
            deadline_at=deadline_at, cancellation=cancellation,
            model_provider=model_provider,
            **({"frozen_session": frozen_corpus.session()} if frozen_corpus is not None else {}))

    def _execute(self, **kwargs) -> str:
        self._calls.metadata = {}
        try:
            result = asyncio.run(self.execute_async(**kwargs))
        except LLMProviderError as exc:  # Only provider failures carry usage and frozen-read metadata.
            # The transport attaches receipts only after receiving SDK events.
            self._calls.metadata = dict(getattr(exc, "codex_metadata", {}))
            if audit := getattr(exc, "frozen_read_audit", None):
                self._calls.metadata["frozen_read_audit"] = audit
            raise
        self._calls.metadata = result["metadata"]
        return result["output_text"]

    def parse(self, **kwargs) -> SchemaT:
        return self.parse_cancellable(**kwargs)

    def parse_cancellable(self, *, system_prompt: str, user_prompt: str,
                          schema: type[SchemaT], temperature: float = 0.2,
                          reasoning_effort: str | None = None, timeout_seconds: float | None = None,
                          max_retries: int | None = None, cancellation: Event | None = None,
                          deadline_at: float | None = None, frozen_corpus=None,
                          validation_context: dict | None = None) -> SchemaT:
        # Temperature is a legacy caller argument, not a supported Codex knob.
        # Preserve caller compatibility without claiming it was applied.
        original_schema = schema.model_json_schema()
        output_schema = strict_schema(original_schema)
        if output_schema is None:
            user_prompt += "\nReturn only JSON matching this schema (preserve arbitrary map keys):\n" + json.dumps(original_schema, ensure_ascii=False)
        text = self._execute(system_prompt=system_prompt, user_prompt=user_prompt,
            output_schema=output_schema, reasoning_effort=reasoning_effort,
            timeout_seconds=timeout_seconds, cancellation=cancellation, deadline_at=deadline_at,
            **({"frozen_corpus": frozen_corpus} if frozen_corpus is not None else {}))
        try:
            return schema.model_validate_json(text, context=validation_context)
        except ValidationError as exc:
            if _is_json_invalid_error(exc):
                last_validation_error: ValidationError | None = None
                for candidate in _extract_json_candidates(text):
                    if candidate == text.strip():
                        continue
                    try:
                        return schema.model_validate_json(candidate, context=validation_context)
                    except ValidationError as candidate_exc:
                        last_validation_error = candidate_exc
                if last_validation_error is not None:
                    raise StructuredOutputError("model structured output failed schema validation") from last_validation_error
            raise StructuredOutputError("model structured output failed schema validation") from exc

    def complete(self, *, system_prompt: str, user_prompt: str, temperature: float = 0.2,
                 reasoning_effort: str | None = None, force_json: bool = False,
                 timeout_seconds: float | None = None, max_retries: int | None = None,
                 max_continuation_attempts: int | None = None) -> str:
        return self._execute(system_prompt=system_prompt,
            user_prompt=user_prompt + ("\nReturn only a JSON object." if force_json else ""),
            reasoning_effort=reasoning_effort, timeout_seconds=timeout_seconds)

    def complete_with_tools(self, *, system_prompt: str, user_prompt: str,
                            tools: list[dict], messages: list[dict] | None = None,
                            temperature: float = 0.2, reasoning_effort: str | None = None) -> dict:
        # This is a decision envelope, not SDK tool execution. Core validates
        # each requested tool and executes it under existing governance.
        schema = {"type": "object", "additionalProperties": False,
            "properties": {"kind": {"type": "string", "enum": ["message", "tool_calls"]},
                "message": {"type": "string"}, "tool_calls": {"type": "array", "items": {
                    "type": "object", "properties": {"tool_name": {"type": "string"},
                        "arguments_json": {"type": "string"}},
                    "required": ["tool_name", "arguments_json"], "additionalProperties": False}}},
            "required": ["kind", "message", "tool_calls"]}
        text = self._execute(system_prompt=system_prompt +
            "\nOnly propose tool decisions as JSON; do not execute tools. Encode arguments as arguments_json.",
            user_prompt=json.dumps({"request": user_prompt, "messages": messages or [],
                                    "available_tools": tools}, ensure_ascii=False),
            output_schema=schema, reasoning_effort=reasoning_effort)
        try:
            value = json.loads(text)
            if value["kind"] == "message":
                if value["tool_calls"]:
                    raise ValueError("message has tool calls")
                return {"kind": "message", "message": value["message"]}
            allowed = {item["name"] for item in tools}
            calls = []
            for item in value["tool_calls"]:
                arguments = json.loads(item["arguments_json"])
                if item["tool_name"] not in allowed or not isinstance(arguments, dict):
                    raise ValueError("invalid tool decision")
                calls.append({"tool_name": item["tool_name"], "arguments": arguments, "call_id": None})
            if value["kind"] != "tool_calls" or not calls:
                raise ValueError("empty tool decision")
            return {"kind": "tool_calls", "tool_calls": calls}
        except (KeyError, ValueError, TypeError) as exc:
            raise StructuredOutputError("invalid Codex tool decision envelope") from exc

    def embed_texts(self, **_kwargs: Any):
        raise LLMUnavailableError("Codex SDK has no embedding provider; use lexical retrieval")
