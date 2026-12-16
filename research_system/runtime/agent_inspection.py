"""Read run snapshots and trim large artifacts for inspection without mutating the board."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from research_system.common.records import parse_optional_record
from research_system.runtime.core.artifact_board import ArtifactBoard
from research_system.runtime.storage.jsonl import read_json
from research_system.runtime.storage.runs.run_store import (
    RunStore,
)


def _parse_metadata(value: Mapping[str, object] | None) -> dict[str, object]:
    return dict(value) if value else {}


def _compact_symbol(item: object) -> object:
    # Legacy reports can mix text and structured symbol records.
    if isinstance(item, dict):
        slim_item = dict(item)
        raw = slim_item.get("raw")
        if isinstance(raw, dict):
            slim_item["raw"] = _compact_dimensions(raw)
        synthesis = slim_item.get("synthesis")
        if isinstance(synthesis, dict):
            slim_item["synthesis"] = {
                k: v
                for k, v in synthesis.items()
                if k
                not in {
                    "raw",
                    "dimensions",
                    "panel",
                    "source_refs",
                    "evidence_records",
                    "snapshots",
                }
            }
        rh = slim_item.get("recovery_history")
        if isinstance(rh, list) and len(rh) > 3:
            slim_item["recovery_history"] = [
                {"omitted_earlier_entries": len(rh) - 3},
                *rh[-3:],
            ]

        return slim_item
    return item


def _compact_dimensions(raw: Mapping[str, object]) -> dict[str, object]:
    dims = raw.get("dimensions")
    fields = dims if isinstance(dims, dict) else None
    slim_raw: dict[str, object] = {
        "ticker": raw.get("ticker"),
        "market": raw.get("market"),
        "dimension_count": len(fields) if fields is not None else 0,
        "omitted_in_replay": True,
    }
    basic_dim = fields.get("0_basic") if fields is not None else None
    basic_data = basic_dim.get("data") if isinstance(basic_dim, dict) else None
    if isinstance(basic_data, dict) and basic_data.get("price") is not None:
        slim_raw["dimensions"] = {
            "0_basic": {
                "data": {
                    k: basic_data[k]
                    for k in ("code", "name", "price", "currency")
                    if k in basic_data
                }
            }
        }
    return slim_raw


def _compact_manifest_item(item: object) -> object:
    record = parse_optional_record(item)
    if record is not None:
        return {
            k: record[k]
            for k in (
                "ordinal",
                "symbol",
                "market",
                "bundle_id",
                "bundle_manifest_hash",
                "weight",
                "contract_version",
            )
            if k in record
        }
    return item


class RunInspection:
    run_store: RunStore

    _HEAVY_INSPECT_ARTIFACT_TYPES = frozenset(
        {"user_request", "snapshot", "stock_snapshot_bundle", "evidence_set"}
    )
    _HEAVY_SOURCE_REF_STRIP_KEYS = frozenset(
        {
            "content",
            "raw_text",
            "body",
            "text",
            "html",
            "text_extraction",
            "snippets",
            "excerpt",
        }
    )
    _HEAVY_SOURCE_REF_CAP = 10

    @classmethod
    def _compact_uzi_native_analysis_content(
        cls, content: dict[str, object]
    ) -> dict[str, Any]:
        """Strip multi-MB raw market snapshots from uzi_native_analysis in /replay so browsers never freeze."""
        updated = dict(content)
        results = updated.get("results")
        if isinstance(results, list):
            updated["results"] = [_compact_symbol(item) for item in results]
        top_rh = updated.get("recovery_history")
        if isinstance(top_rh, list) and len(top_rh) > 5:
            updated["recovery_history"] = [
                {"omitted_earlier_entries": len(top_rh) - 5},
                *top_rh[-5:],
            ]
        return updated

    @classmethod
    def _compact_inspect_artifact(cls, row: dict[str, Any]) -> dict[str, Any]:
        """Keep heavy raw-data artifacts lightweight for /replay polling without touching final reports."""
        artifact_type = str(row.get("artifact_type") or "")
        if artifact_type == "uzi_native_analysis":
            content = row.get("content")
            if isinstance(content, dict):
                updated = dict(row)
                updated["content"] = cls._compact_uzi_native_analysis_content(content)
                metadata = _parse_metadata(updated.get("metadata"))
                metadata["replay_compacted"] = True
                updated["metadata"] = metadata
                return updated
            return row
        if artifact_type not in cls._HEAVY_INSPECT_ARTIFACT_TYPES:
            return row
        source_refs = row.get("source_refs")
        if not isinstance(source_refs, list) or not source_refs:
            return row
        orig_len = len(source_refs)
        compacted_refs: list[Any] = []
        stripped_any = orig_len > cls._HEAVY_SOURCE_REF_CAP
        for ref in source_refs[: cls._HEAVY_SOURCE_REF_CAP]:
            if isinstance(ref, dict):
                slim = {}
                for k, v in ref.items():
                    if k in cls._HEAVY_SOURCE_REF_STRIP_KEYS:
                        stripped_any = True
                        continue
                    slim[k] = v
                compacted_refs.append(slim)
            else:
                compacted_refs.append(ref)
        if not stripped_any:
            return row
        updated = dict(row)
        updated["source_refs"] = compacted_refs
        metadata = _parse_metadata(updated.get("metadata"))
        metadata["source_ref_total_count"] = orig_len
        metadata["source_refs_compacted"] = True
        updated["metadata"] = metadata
        return updated

    @classmethod
    def _compact_inspect_request_slots(
        cls, slots: dict[str, object]
    ) -> dict[str, object]:
        changed = False
        compact = dict(slots)
        manifest = compact.get("report_data_manifest")
        if isinstance(manifest, dict):
            slim_manifest = dict(manifest)
            items = slim_manifest.get("items")
            if isinstance(items, list):
                slim_manifest["items"] = [
                    _compact_manifest_item(item) for item in items
                ]
                changed = True
            preflight = slim_manifest.get("input_preflight")
            if isinstance(preflight, (list, dict)) and len(preflight) > 0:
                slim_manifest["input_preflight"] = {
                    "compacted": True,
                    "item_count": len(preflight),
                }
                changed = True
            if changed:
                compact["report_data_manifest"] = slim_manifest
        bundle = compact.get("market_data_bundle")
        if isinstance(bundle, dict) and isinstance(bundle.get("bundles"), list):
            slim_bundles = []
            for entry in bundle["bundles"]:
                if isinstance(entry, dict):
                    slim_entry = {k: v for k, v in entry.items() if k != "items"}
                    if isinstance(entry.get("items"), list):
                        slim_entry["item_count"] = len(entry["items"])
                    slim_bundles.append(slim_entry)
                else:
                    slim_bundles.append(entry)
            compact["market_data_bundle"] = {**bundle, "bundles": slim_bundles}
            changed = True
        for heavy_key in ("snapshots", "native_quant_auxiliary_recording"):
            if heavy_key in compact:
                compact.pop(heavy_key, None)
                changed = True
        return compact if changed else slots

    @classmethod
    def _compact_inspect_request(cls, raw: object) -> object:
        request = parse_optional_record(raw)
        if request is None:
            return raw
        updated = dict(request)
        slots = parse_optional_record(updated.get("slots"))
        if slots is not None:
            updated["slots"] = cls._compact_inspect_request_slots(slots)
        for nested_key in ("request", "request_intake"):
            nested = updated.get(nested_key)
            if isinstance(nested, dict) and isinstance(nested.get("slots"), dict):
                updated[nested_key] = {
                    **nested,
                    "slots": cls._compact_inspect_request_slots(nested["slots"]),
                }
        return updated

    def count_artifacts(self, run_id: str) -> int:
        root = self.run_store.load_run_paths(run_id).root
        board_path = root / "artifact_board.jsonl"
        if not board_path.exists():
            return 0
        return ArtifactBoard(board_path).count(thread_id=None)

    def report_artifacts(self, run_id: str) -> list[dict[str, Any]]:
        """Load only the active artifacts needed to render UZI HTML/PDF reports."""
        root = self.run_store.load_run_paths(run_id).root
        board_path = root / "artifact_board.jsonl"
        if not board_path.exists():
            return []
        board = ArtifactBoard(board_path)
        rows = [
            artifact.model_dump(mode="json")
            for artifact in board.list_artifacts(
                thread_id=None,
                status="active",
                artifact_types=frozenset(
                    {
                        "uzi_native_analysis",
                        "research_report",
                        "uzi_native_command_result",
                    }
                ),
            )
        ]
        bundle_header = board.read_bundle_collection_header(thread_id=None)
        if bundle_header is not None:
            rows.append(bundle_header)
        return rows

    def inspect_run(
        self,
        run_id: str,
        *,
        include_artifacts: bool = True,
        omit_heavy_content: bool = True,
    ) -> dict[str, Any]:
        root = self.run_store.load_run_paths(run_id).root
        turn_state = read_json(root / "turn_state.json")
        snapshot = read_json(root / "execution_snapshot.json")

        def _load_artifacts() -> list[dict[str, Any]]:
            if not include_artifacts:
                return []
            board_path = root / "artifact_board.jsonl"
            if not board_path.exists():
                return []
            omit = self._HEAVY_INSPECT_ARTIFACT_TYPES if omit_heavy_content else None
            rows = [
                artifact.model_dump(mode="json")
                for artifact in ArtifactBoard(board_path).list_artifacts(
                    thread_id=None,
                    omit_content_types=omit,
                )
            ]
            if omit_heavy_content:
                rows = [self._compact_inspect_artifact(row) for row in rows]
            return rows

        def _load_request(filename: str) -> object:
            payload = read_json(root / filename)
            return (
                self._compact_inspect_request(payload)
                if omit_heavy_content
                else payload
            )

        if snapshot is None:
            core_state = read_json(root / "main_agent_state.json")
            if core_state is not None:
                return {
                    "mode": "core",
                    "request": _load_request("request.json"),
                    "snapshot": core_state,
                    "turn": turn_state,
                    "task": read_json(root / "task_state.json"),
                    "artifacts": _load_artifacts(),
                }
            if read_json(root / "agent_os_pending.json") is not None:
                return {
                    "mode": "pending",
                    "request": _load_request("request.json"),
                    "snapshot": read_json(root / "run_state.json")
                    or {
                        "run_id": run_id,
                        "status": "received",
                    },
                    "turn": turn_state,
                    "task": read_json(root / "task_state.json"),
                    "artifacts": [],
                }
            raise KeyError(f"run has no canonical execution snapshot: {run_id}")
        return {
            "mode": "graph",
            "request": _load_request("agent_os_request.json"),
            "snapshot": snapshot,
            "turn": turn_state,
            "task": read_json(root / "task_state.json"),
            "main_agent_state": read_json(root / "main_agent_state.json"),
            "artifacts": _load_artifacts(),
        }
