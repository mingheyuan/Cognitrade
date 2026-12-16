from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass
from pathlib import Path
from typing import Any, NotRequired, TypedDict


def canonical_json_bytes(payload: Any) -> bytes:
    """Serialize backtest inputs and results with the repository's hash contract."""
    return json.dumps(
        payload,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
        default=str,
    ).encode("utf-8")


def json_content_hash(payload: Any) -> str:
    return hashlib.sha256(canonical_json_bytes(payload)).hexdigest()


class StoredReference(TypedDict):
    content_hash: str
    uri: str
    size_bytes: int


class StoredResultFields(TypedDict):
    """Fields consumed when recording a completed result or retrying it."""

    metrics: dict[str, object]
    market_data_manifest: NotRequired[StoredReference | None]


@dataclass(frozen=True)
class StoredObject:
    uri: str
    content_hash: str
    size_bytes: int


class ContentAddressedResultStore:
    def __init__(self, root: Path) -> None:
        self.root = Path(root)
        self.root.mkdir(parents=True, exist_ok=True)

    def put_json(self, payload: dict[str, Any]) -> StoredObject:
        content = canonical_json_bytes(payload)
        digest = hashlib.sha256(content).hexdigest()
        parent = self.root / digest[:2]
        parent.mkdir(parents=True, exist_ok=True)
        destination = parent / f"{digest}.json"
        if not destination.exists():
            temporary = parent / f".{digest}.tmp"
            temporary.write_bytes(content)
            temporary.replace(destination)
        return StoredObject(
            uri=str(destination.resolve()),
            content_hash=digest,
            size_bytes=len(content),
        )

    @staticmethod
    def get_json(uri: str) -> dict[str, Any]:
        path = Path(uri)
        payload: dict[str, object] = json.loads(path.read_text(encoding="utf-8"))
        return payload


__all__ = [
    "ContentAddressedResultStore",
    "StoredObject",
    "StoredReference",
    "StoredResultFields",
    "canonical_json_bytes",
    "json_content_hash",
]
