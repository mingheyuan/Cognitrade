"""Retain the provenance of observations carried into a recovered draft."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from copy import deepcopy
from dataclasses import dataclass
from datetime import datetime
from typing import TYPE_CHECKING, Any

from research_system.common.timeutil import as_aware_utc
from research_system.market_data.contracts import (
    EvidenceGrade,
    EvidenceInput,
    SnapshotIngestInput,
    canonical_json,
)
from research_system.market_data.models import MarketDataEvidence, MarketDataSnapshot

if TYPE_CHECKING:
    from research_system.market_data.research_archive import ResearchDocumentStore


_TRANSPORT_KEYS = ("_uzi_root_fields", "_uzi_top_level_fields")
_UNADJUSTED = frozenset({"none", "unadjusted", "raw"})


@dataclass(frozen=True)
class RecoverySource:
    snapshot_id: str
    content_hash: str
    payload: Mapping[str, Any]
    manifest: Mapping[str, Any]
    field_sources: Mapping[str, object]

    @classmethod
    def from_db(cls, row: MarketDataSnapshot) -> RecoverySource:
        return cls(
            row.id,
            row.content_hash,
            row.payload_json or {},
            row.query_manifest_json or {},
            row.field_sources_json or {},
        )

    def preserve_source(self, ingest: SnapshotIngestInput) -> None:
        envelope = self.payload.get(
            "_uzi_collector_original_result", self.payload.get("_uzi_raw_result")
        )
        if isinstance(envelope, Mapping):
            ingest.payload["_uzi_collector_original_result"] = deepcopy(dict(envelope))
        ingest.query_manifest["agent_recovery"].update(
            input_snapshot_id=self.snapshot_id,
            input_snapshot_hash=self.content_hash,
            working_result="project_native_result",
            original_collector_result="payload._uzi_collector_original_result",
        )
        ingest.field_sources = {**deepcopy(self.field_sources), **ingest.field_sources}
        if ingest.dimension == "2_kline":
            self._preserve_prices(ingest)

    def _preserve_prices(self, ingest: SnapshotIngestInput) -> None:
        manifest = ingest.query_manifest
        evidence = self.manifest.get("price_evidence")
        if isinstance(evidence, Mapping) and not manifest.get("price_evidence"):
            manifest["price_evidence"] = deepcopy(dict(evidence))
        queries = self.manifest.get("field_queries")
        current = manifest.get("field_queries")
        for name in ("corporate_actions", "adjustment_factors"):
            if not ingest.payload.get(name) and isinstance(
                self.payload.get(name), list
            ):
                ingest.payload[name] = deepcopy(self.payload[name])
            if (
                isinstance(queries, Mapping)
                and isinstance(queries.get(name), Mapping)
                and (not current or name not in current)
            ):
                manifest.setdefault("field_queries", {})[name] = deepcopy(
                    dict(queries[name])
                )
        adjustment = _parse_adjustment(self.manifest)
        new_adjustment = _parse_adjustment(manifest)
        if (
            adjustment in _UNADJUSTED
            and new_adjustment not in _UNADJUSTED
            and isinstance(self.payload.get("ohlcv"), list)
            and self.payload["ohlcv"]
        ):
            ingest.payload["ohlcv"] = deepcopy(self.payload["ohlcv"])
            coverage = manifest.get("coverage")
            manifest["coverage"] = {
                **(dict(coverage) if coverage else {}),
                "ohlcv_adjustment": adjustment,
            }

    def preserve_evidence(
        self,
        ingest: SnapshotIngestInput,
        facts: Mapping[str, object],
        transported: Mapping[str, object],
        evidence: Sequence[MarketDataEvidence],
    ) -> None:
        unchanged = all(
            (key in facts) == (key in transported)
            and facts.get(key) == transported.get(key)
            for key in _TRANSPORT_KEYS
        )
        if unchanged and self.manifest.get("native_symbol_transport"):
            for key in _TRANSPORT_KEYS:
                if key in self.payload:
                    ingest.payload[key] = deepcopy(self.payload[key])
            ingest.query_manifest["native_symbol_transport"] = deepcopy(
                self.manifest["native_symbol_transport"]
            )
            # A copy of a prior observation is not a newly fetched root bonus.
            ingest.evidence = [
                row
                for row in ingest.evidence
                if row.source_kind != "native_symbol_transport"
            ]
        known = {row.evidence_key() for row in ingest.evidence}
        for row in evidence:
            if row.source_kind == "native_symbol_transport" and not unchanged:
                continue
            item = _parse_evidence(row)
            key = item.evidence_key()
            if key not in known:
                known.add(key)
                ingest.evidence.append(item)


def _parse_adjustment(manifest: Mapping[str, Any]) -> str:
    return (
        str((manifest.get("coverage") or {}).get("ohlcv_adjustment") or "")
        .strip()
        .lower()
    )


def _parse_evidence(row: MarketDataEvidence) -> EvidenceInput:
    return EvidenceInput.model_validate(
        {
            "provider": row.provider,
            "source_url": row.source_url,
            "source_kind": row.source_kind,
            "title": row.title,
            "mime_type": row.mime_type,
            "content_hash": row.content_hash,
            "content_ref": row.content_ref,
            "inline_content": row.inline_content,
            "published_at": as_aware_utc(row.published_at),
            "observed_at": as_aware_utc(row.observed_at),
            "grade": row.grade,
            "immutable_proof": row.immutable_proof,
            "is_manual": row.is_manual,
            "metadata": deepcopy(row.metadata_json or {}),
        }
    )


def parse_postfetch_observations(
    recovered: Mapping[str, Any],
    ingest: SnapshotIngestInput,
    dimension: str,
    store: ResearchDocumentStore | None,
) -> None:
    postfetch = (recovered.get("facts") or {}).get("_uzi_postfetch")
    if not isinstance(postfetch, Mapping) or store is None:
        return
    receipts = []
    for observation in postfetch.get("observations", []):
        receipt = {
            key: deepcopy(value)
            for key, value in observation.items()
            if key != "response"
        }
        if "response" in observation:
            content = canonical_json(observation["response"]).encode("utf-8")
            digest, reference = store.put(content, suffix="json")
            observed = datetime.fromisoformat(observation["observed_at"])
            receipt.update(content_hash=digest, content_ref=reference)
            ingest.evidence.append(
                EvidenceInput(
                    provider=observation["source_id"],
                    source_kind="native_postfetch_observation",
                    source_url=(observation.get("request") or {}).get("url"),
                    content_hash=digest,
                    content_ref=reference,
                    mime_type="application/json",
                    observed_at=observed,
                    published_at=observed,
                    grade=EvidenceGrade.C,
                    immutable_proof=True,
                    metadata={
                        "purpose": "native_postfetch_input",
                        "dimension": dimension,
                        "request": observation.get("request"),
                        "version": postfetch["version"],
                        "historical_reconstruction": False,
                        "research_document": False,
                        "publication_time_basis": "observed_upper_bound",
                        "source_published_at": None,
                    },
                )
            )
        receipts.append(receipt)
    manifest = {"version": postfetch["version"], "observations": receipts}
    ingest.query_manifest["native_postfetch"] = manifest
    if isinstance(postfetch.get("search_budget"), Mapping):
        manifest["search_budget"] = deepcopy(postfetch["search_budget"])
