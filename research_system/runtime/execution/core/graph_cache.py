"""Idempotency receipts, lineage rebinding, cache keys and freshness."""

from __future__ import annotations

import hashlib
import json
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from research_system.common.records import parse_optional_record
from research_system.runtime.event_store import (
    record_runtime_failure,
)
from research_system.runtime.execution.core.graph_events import (
    GraphEvents,
)
from research_system.runtime.storage.jsonl import read_json, write_json
from research_system.schemas.artifacts import (
    ArtifactRecord,
)
from research_system.schemas.execution_graph import (
    ExecutionNode,
)
from research_system.schemas.execution_runtime import (
    ExecutionRunSnapshot,
    ExecutionUsage,
    NodeExecutionOutput,
)


def _read_cache_entry(path: Path) -> tuple[dict[str, object], dict[str, object]] | None:
    """Read the envelope first. Validate model fields only after checking freshness."""
    payload = parse_optional_record(read_json(path))
    if payload is None:
        return None
    output = parse_optional_record(payload.get("output"))
    return (payload, output) if output is not None else None


class GraphCache(GraphEvents):
    def _load_idempotency_output(
        self,
        snapshot: ExecutionRunSnapshot,
        node: ExecutionNode,
    ) -> NodeExecutionOutput | None:
        path = self._idempotency_path(snapshot, node)
        if path is None:
            return None
        entry = _read_cache_entry(path)
        if entry is None:
            return None
        _, raw_output = entry
        output = NodeExecutionOutput.model_validate(raw_output)
        output.usage = ExecutionUsage()
        output.artifacts = [
            draft.model_copy(
                update={
                    "parent_artifact_ids": [],
                    "supersedes_artifact_id": None,
                    # Cached receipts are portable execution results, not
                    # provenance for the current Run's input artifacts.
                    "source_refs": [],
                },
                deep=True,
            )
            for draft in output.artifacts
        ]
        return output

    def _save_idempotency_output(
        self,
        snapshot: ExecutionRunSnapshot,
        node: ExecutionNode,
        output: NodeExecutionOutput,
    ) -> None:
        path = self._idempotency_path(snapshot, node)
        if path is None:
            return
        if (
            node.capability == "finance.ashare.snapshot.collect"
            and len(output.artifacts) > 50
        ):
            return
        receipt_output = output.model_copy(
            update={
                "artifacts": [
                    draft.model_copy(
                        update={
                            "parent_artifact_ids": [],
                            "supersedes_artifact_id": None,
                        },
                        deep=False,
                    )
                    for draft in output.artifacts
                ]
            },
            deep=False,
        )
        write_json(
            path,
            {
                "domain_id": snapshot.graph.domain_id,
                "capability": node.capability,
                "executor": node.executor,
                "idempotency_key": node.idempotency_key,
                "output": receipt_output.model_dump(mode="json"),
            },
            compact=True,
        )

    def _idempotency_path(
        self,
        snapshot: ExecutionRunSnapshot,
        node: ExecutionNode,
    ) -> Path | None:
        if (
            node.side_effect_level not in {"write_local", "write_external"}
            or not node.idempotency_key
        ):
            return None
        digest = hashlib.sha256(
            json.dumps(
                {
                    "domain_id": snapshot.graph.domain_id,
                    "capability": node.capability,
                    "idempotency_key": node.idempotency_key,
                },
                sort_keys=True,
                separators=(",", ":"),
            ).encode("utf-8")
        ).hexdigest()
        return (
            self.cache_root
            / "idempotency"
            / snapshot.graph.domain_id
            / f"{digest}.json"
        )

    def _load_cached_output(
        self,
        snapshot: ExecutionRunSnapshot,
        node: ExecutionNode,
        inputs: list[ArtifactRecord],
    ) -> NodeExecutionOutput | None:
        path = self._cache_path(snapshot, node, inputs)
        if path is None:
            return None
        entry = _read_cache_entry(path)
        if entry is None:
            return None
        payload, raw_output = entry
        expected_context = self._cache_context(snapshot, node, inputs)
        if payload.get("cache_context") != expected_context:
            self._emit(
                "graph_node_cache_rejected",
                node_id=node.node_id,
                reason="cache_context_mismatch",
            )
            return None
        ttl = self._node_freshness_ttl(node)
        if ttl == 0:
            self._emit(
                "graph_node_cache_rejected",
                node_id=node.node_id,
                reason="freshness_ttl_zero",
            )
            return None
        if ttl is not None:
            expires_at = self._parse_cache_time(payload.get("expires_at"))
            if expires_at is None:
                created_at = self._parse_cache_time(payload.get("created_at"))
                expires_at = created_at + timedelta(seconds=ttl) if created_at else None
            if expires_at is None:
                self._emit(
                    "graph_node_cache_rejected",
                    node_id=node.node_id,
                    reason="cache_freshness_metadata_missing",
                )
                return None
            if expires_at <= datetime.now(UTC):
                self._emit(
                    "graph_node_cache_expired",
                    node_id=node.node_id,
                    expires_at=expires_at.isoformat(),
                    freshness_ttl_seconds=ttl,
                )
                return None
        output = NodeExecutionOutput.model_validate(raw_output)
        output.usage = ExecutionUsage()
        output.artifacts = [
            draft.model_copy(
                update={
                    "parent_artifact_ids": [],
                    "supersedes_artifact_id": None,
                    "source_refs": [],
                },
                deep=True,
            )
            for draft in output.artifacts
        ]
        return output

    def _save_cached_output(
        self,
        snapshot: ExecutionRunSnapshot,
        node: ExecutionNode,
        inputs: list[ArtifactRecord],
        output: NodeExecutionOutput,
    ) -> None:
        path = self._cache_path(snapshot, node, inputs)
        if path is None:
            return
        ttl = self._node_freshness_ttl(node)
        if ttl == 0:
            return
        if (
            node.capability == "finance.ashare.snapshot.collect"
            and len(output.artifacts) > 50
        ):
            # Multi-stock frozen snapshot collector outputs are already durable on
            # ArtifactBoard and backed by immutable DB Bundles; duplicating 200+ MB
            # into a separate run cache file adds ~20 min of JSON serialization.
            return
        cache_output = output.model_copy(
            update={
                "artifacts": [
                    draft.model_copy(
                        update={
                            "parent_artifact_ids": [],
                            "supersedes_artifact_id": None,
                        },
                        deep=False,
                    )
                    for draft in output.artifacts
                ]
            },
            deep=False,
        )
        created_at = datetime.now(UTC)
        expires_at = created_at + timedelta(seconds=ttl) if ttl is not None else None
        write_json(
            path,
            {
                "domain_id": snapshot.graph.domain_id,
                "domain_version": snapshot.graph.metadata.get("domain_version"),
                "capability": node.capability,
                "executor": node.executor,
                "created_at": created_at.isoformat(),
                "expires_at": expires_at.isoformat() if expires_at else None,
                "freshness_ttl_seconds": ttl,
                "cache_scope": node.cache_scope,
                "cache_context": self._cache_context(snapshot, node, inputs),
                "output": cache_output.model_dump(mode="json"),
            },
            compact=True,
        )

    @staticmethod
    def _node_freshness_ttl(node: ExecutionNode) -> int | None:
        value = node.metadata.get("freshness_ttl_seconds")
        if value is None:
            return None
        try:
            return max(int(value), 0)
        except (TypeError, ValueError) as exc:
            # Legacy entries may lack usable expiry metadata.
            record_runtime_failure("graph.freshness_ttl", exc)
            return None

    @staticmethod
    def _parse_cache_time(value: Any) -> datetime | None:
        if not value:
            return None
        try:
            parsed = datetime.fromisoformat(str(value))
        except (TypeError, ValueError) as exc:
            # Legacy entries may lack usable expiry metadata.
            record_runtime_failure("graph.cache_timestamp", exc)
            return None
        if parsed.tzinfo is None:
            return parsed.replace(tzinfo=UTC)
        return parsed.astimezone(UTC)

    def _cache_path(
        self,
        snapshot: ExecutionRunSnapshot,
        node: ExecutionNode,
        inputs: list[ArtifactRecord],
    ) -> Path | None:
        if (
            not snapshot.graph.governance.cache_enabled
            or not node.replayable
            or node.cache_scope is None
            or node.side_effect_level in {"write_local", "write_external"}
        ):
            return None
        key_payload = self._cache_context(snapshot, node, inputs)
        digest = hashlib.sha256(
            json.dumps(key_payload, sort_keys=True, separators=(",", ":")).encode(
                "utf-8"
            )
        ).hexdigest()
        if node.cache_scope == "run":
            root = self.run_root / "cache" / "run"
        elif node.cache_scope == "thread":
            root = self.cache_root / "thread" / snapshot.thread_id
        else:
            root = self.cache_root / "global"
        return root / f"{digest}.json"

    def _cache_context(
        self,
        snapshot: ExecutionRunSnapshot,
        node: ExecutionNode,
        inputs: list[ArtifactRecord],
    ) -> dict[str, object]:
        input_payload = [
            {
                "artifact_type": artifact.artifact_type,
                "schema_version": artifact.schema_version,
                "content_hash": artifact.content_hash,
                "status": artifact.status,
                "source_refs": artifact.source_refs,
            }
            for artifact in inputs
        ]
        input_fingerprint = hashlib.sha256(
            json.dumps(
                input_payload, sort_keys=True, default=str, separators=(",", ":")
            ).encode("utf-8")
        ).hexdigest()
        node_inputs = dict(node.inputs)
        assumption_payload = (
            node.metadata.get("assumptions") or node_inputs.get("assumptions") or {}
        )
        assumption_fingerprint = node.metadata.get("assumption_fingerprint")
        if not assumption_fingerprint:
            assumption_fingerprint = hashlib.sha256(
                json.dumps(
                    assumption_payload,
                    sort_keys=True,
                    default=str,
                    separators=(",", ":"),
                ).encode("utf-8")
            ).hexdigest()
        providers = sorted(
            {
                str(
                    ref.get("provider") or ref.get("provider_id") or ref.get("id") or ""
                )
                for artifact in inputs
                for ref in artifact.source_refs
                if isinstance(ref, dict)
                and str(
                    ref.get("provider") or ref.get("provider_id") or ref.get("id") or ""
                )
            }
        )
        return {
            "domain_id": snapshot.graph.domain_id,
            "domain_version": snapshot.graph.metadata.get("domain_version"),
            "capability": node.capability,
            "executor": node.executor,
            "artifact_type": sorted({port.artifact_type for port in node.produces}),
            "snapshot_dimension": node.metadata.get("dimension")
            or node.metadata.get("snapshot_dimension"),
            "cache_key": node.cache_key,
            "provider": providers,
            "profile": node.metadata.get("research_profile")
            or snapshot.graph.metadata.get("research_profile"),
            "capability_version": node.metadata.get("capability_version"),
            "methodology_version": node.metadata.get("methodology_version"),
            "policy_version": node.metadata.get("policy_version"),
            "data_period": node.metadata.get("data_period_policy") or {},
            "input_artifact_fingerprint": input_fingerprint,
            "assumption_fingerprint": assumption_fingerprint,
            "universe_or_scope": node.metadata.get("universe_or_scope")
            or node_inputs.get("universe_or_scope")
            or {},
            "node_inputs": hashlib.sha256(
                json.dumps(
                    node.inputs, sort_keys=True, default=str, separators=(",", ":")
                ).encode("utf-8")
            ).hexdigest(),
            "freshness_ttl_seconds": node.metadata.get("freshness_ttl_seconds"),
            "cache_scope": node.cache_scope,
        }
