from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

from research_system.runtime.core.artifact_board import ArtifactBoard
from research_system.runtime.roles import ChildTurnRuntime
from research_system.schemas.artifacts import (
    ArtifactRecord,
)
from research_system.schemas.protocol import (
    RequestEnvelope,
)
from research_system.schemas.turn_runtime import (
    ChildTurnSnapshot,
    TurnSnapshot,
)


def project_child_artifacts(
    *,
    parent_root: Path,
    parent_turn: TurnSnapshot,
    child: ChildTurnSnapshot,
    artifact_ids: list[str],
    parent_request: RequestEnvelope,
) -> None:
    """Consume ChildTurn artifacts into the parent Board at a safe point.

    A child Core Turn owns a namespaced Board.  Returning only its IDs is
    insufficient: the parent response validator cannot prove ownership or
    lineage from the child filesystem.  Projection keeps the stable ID,
    rewrites identity scope to the parent request, and records the child
    provenance in metadata.
    """
    requested_ids = {str(item).strip() for item in artifact_ids if str(item).strip()}
    if not requested_ids:
        return
    parent_board = ArtifactBoard(parent_root / "artifact_board.jsonl")
    parent_board.bind_thread(parent_turn.thread_id)
    existing = {
        item.artifact_id: item
        for item in parent_board.list_artifact_headers(
            thread_id=None,
            run_id=parent_turn.run_id,
            include_invalidated=True,
        )
    }
    child_root = ChildTurnRuntime(parent_root).storage_root(child.child_turn_id)
    child_board = ArtifactBoard(child_root / "artifact_board.jsonl")
    child_records = (
        {
            item.artifact_id: item
            for item in child_board.list_artifacts(
                thread_id=None,
                run_id=parent_turn.run_id,
                include_invalidated=True,
            )
        }
        if child_board.path.exists()
        else {}
    )

    ordered = _child_lineage(requested_ids, child, child_records, existing)
    projection = _Projection(
        parent_board, parent_turn, parent_request, child, existing, child_records
    )
    projections = []
    for artifact_id in ordered:
        record = projection.project(artifact_id)
        if record is not None:
            projections.append(record)
    if projections:
        parent_board.add_many(projections)
    for artifact_id in requested_ids:
        projected = (
            parent_board.get_header(artifact_id)
            if projections
            else existing.get(artifact_id) or parent_board.get_header(artifact_id)
        )
        if projected is None:
            raise ValueError(f"ChildTurn artifact projection failed: {artifact_id}")
        _validate_parent_artifact_scope(
            projected, parent_turn=parent_turn, parent_request=parent_request
        )


def _child_lineage(
    requested_ids: set[str],
    child: ChildTurnSnapshot,
    child_records: dict[str, ArtifactRecord],
    existing: dict[str, ArtifactRecord],
) -> list[str]:
    ordered: list[str] = []
    visiting: set[str] = set()
    visited: set[str] = set()

    def visit(artifact_id: str) -> None:
        if artifact_id in visited:
            return
        if artifact_id in visiting:
            raise ValueError(f"cyclic ChildTurn artifact lineage: {artifact_id}")
        visiting.add(artifact_id)
        record = child_records.get(artifact_id)
        if record is None:
            if artifact_id not in existing:
                raise ValueError(
                    f"ChildTurn artifact is missing from both child and parent Board: "
                    f"{child.child_turn_id}->{artifact_id}"
                )
        else:
            for parent_id in record.parent_artifact_ids:
                if parent_id in child_records:
                    visit(parent_id)
                elif parent_id not in existing:
                    raise ValueError(
                        f"ChildTurn artifact lineage is not available in the parent Run: "
                        f"{artifact_id}->{parent_id}"
                    )
        visiting.remove(artifact_id)
        visited.add(artifact_id)
        ordered.append(artifact_id)

    for artifact_id in sorted(requested_ids):
        visit(artifact_id)

    return ordered


@dataclass(frozen=True)
class _Projection:
    parent_board: ArtifactBoard
    parent_turn: TurnSnapshot
    parent_request: RequestEnvelope
    child: ChildTurnSnapshot
    existing: dict[str, ArtifactRecord]
    child_records: dict[str, ArtifactRecord]

    def project(self, artifact_id: str) -> ArtifactRecord | None:
        source = self.child_records.get(artifact_id)
        if source is not None:
            if source.run_id != self.parent_turn.run_id:
                raise ValueError(
                    f"ChildTurn artifact run scope mismatch: {artifact_id}"
                )
            if source.thread_id != self.child.child_thread_id:
                raise ValueError(
                    f"ChildTurn artifact thread scope mismatch: {artifact_id}"
                )
        if artifact_id in self.existing:
            return self._existing_record(artifact_id)
        # The lineage walk rejected IDs missing from both boards.
        return self._child_record(self.child_records[artifact_id])

    def _existing_record(self, artifact_id: str) -> ArtifactRecord | None:
        parent_board = self.parent_board
        parent_turn = self.parent_turn
        parent_request = self.parent_request
        child = self.child
        current = self.existing[artifact_id]
        if (
            current.thread_id != parent_turn.thread_id
            and current.run_id == parent_turn.run_id
            and current.request_id == parent_turn.request_id
        ):
            full_current = parent_board.get(artifact_id) or current
            return full_current.model_copy(
                update={
                    "thread_id": parent_turn.thread_id,
                    "user_id": parent_request.user_id,
                    "tenant_id": parent_request.tenant_id,
                    "metadata": {
                        **dict(full_current.metadata),
                        "projected_from_graph_child": child.child_turn_id,
                        "source_thread_id": full_current.thread_id,
                    },
                }
            )
        _validate_parent_artifact_scope(
            current, parent_turn=parent_turn, parent_request=parent_request
        )
        return None

    def _child_record(self, source: ArtifactRecord) -> ArtifactRecord:
        artifact_id = source.artifact_id
        parent_turn = self.parent_turn
        parent_request = self.parent_request
        child = self.child
        source_refs: list[dict[str, object]] = []
        for source_ref in source.source_refs:
            ref = dict(source_ref)
            source_type = str(ref.get("type") or "").strip()
            source_id = str(ref.get("id") or "").strip()
            if source_type == "request":
                if source_id not in {"", source.request_id, parent_turn.request_id}:
                    raise ValueError(
                        f"ChildTurn artifact request lineage mismatch: {artifact_id}"
                    )
                ref["id"] = parent_turn.request_id
            elif (
                source_type == "artifact"
                and source_id not in self.child_records
                and source_id not in self.existing
            ):
                raise ValueError(
                    f"ChildTurn artifact source is outside the parent Run: {artifact_id}->{source_id}"
                )
            source_refs.append(ref)
        return source.model_copy(
            update={
                "thread_id": parent_turn.thread_id,
                "request_id": parent_turn.request_id,
                "user_id": parent_request.user_id,
                "tenant_id": parent_request.tenant_id,
                "source_refs": source_refs,
                "metadata": {
                    **dict(source.metadata),
                    "projected_from_child_turn": child.child_turn_id,
                    "child_thread_id": child.child_thread_id,
                    "source_artifact_id": source.artifact_id,
                },
            }
        )


def normalize_root_artifact_scope(
    *,
    parent_root: Path,
    parent_turn: TurnSnapshot,
    parent_request: RequestEnvelope,
    artifact_ids: list[str],
) -> None:
    """Project Graph-owned records onto the canonical Root thread."""
    board = ArtifactBoard(parent_root / "artifact_board.jsonl")
    board.bind_thread(parent_turn.thread_id)
    records = {
        item.artifact_id: item
        for item in board.list_artifact_headers(
            thread_id=None,
            run_id=parent_turn.run_id,
            include_invalidated=True,
        )
    }
    ordered: list[str] = []
    visited: set[str] = set()

    def visit(artifact_id: str) -> None:
        if artifact_id in visited:
            return
        record = records.get(artifact_id)
        if record is None:
            return
        visited.add(artifact_id)
        for parent_id in record.parent_artifact_ids:
            visit(parent_id)
        ordered.append(artifact_id)

    for artifact_id in artifact_ids:
        visit(str(artifact_id).strip())
    projections: list[ArtifactRecord] = []
    for artifact_id in ordered:
        record = records[artifact_id]
        if (
            record.run_id != parent_turn.run_id
            or record.request_id != parent_turn.request_id
        ):
            continue
        if record.thread_id == parent_turn.thread_id:
            continue
        full_record = board.get(artifact_id) or record
        projections.append(
            full_record.model_copy(
                update={
                    "thread_id": parent_turn.thread_id,
                    "user_id": parent_request.user_id,
                    "tenant_id": parent_request.tenant_id,
                    "metadata": {
                        **dict(full_record.metadata),
                        "projected_to_root_thread": parent_turn.thread_id,
                        "source_thread_id": full_record.thread_id,
                    },
                }
            )
        )
    if projections:
        board.add_many(projections)


def _validate_parent_artifact_scope(
    artifact: ArtifactRecord,
    *,
    parent_turn: TurnSnapshot,
    parent_request: RequestEnvelope,
) -> None:
    if artifact.run_id != parent_turn.run_id:
        raise ValueError(
            f"artifact does not belong to the parent Run: {artifact.artifact_id}"
        )
    if artifact.request_id != parent_turn.request_id:
        raise ValueError(
            f"artifact request scope does not match the parent Turn: {artifact.artifact_id}"
        )
    if artifact.thread_id != parent_turn.thread_id:
        raise ValueError(
            f"artifact thread scope does not match the parent Turn: {artifact.artifact_id}"
        )
    if (
        artifact.user_id not in (None, "")
        and artifact.user_id != parent_request.user_id
    ):
        raise ValueError(
            f"artifact user scope does not match the parent Turn: {artifact.artifact_id}"
        )
    if (
        artifact.tenant_id not in (None, "")
        and artifact.tenant_id != parent_request.tenant_id
    ):
        raise ValueError(
            f"artifact tenant scope does not match the parent Turn: {artifact.artifact_id}"
        )
