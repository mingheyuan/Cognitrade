from __future__ import annotations

from collections import OrderedDict
from collections.abc import Callable
from typing import TypeVar
import hashlib
import json
from pathlib import Path
from threading import RLock
import time

from research_system.common.records import parse_optional_record, parse_values
from research_system.runtime.storage.jsonl import read_json
from research_system.schemas.artifacts import ArtifactRecord


_LOCKS_GUARD = RLock()
_LOCKS: dict[str, RLock] = {}
_INDEX_CACHE_MAX = 64
_INDEX_CACHE: OrderedDict[str, _BoardIndex] = OrderedDict()
_UNSET = object()


class _IndexedEntry:
    __slots__ = (
        "offset",
        "length",
        "header_len",
        "artifact_id",
        "artifact_type",
        "artifact_version",
        "supersedes_artifact_id",
        "thread_id",
        "executor",
        "capability",
        "status",
        "run_id",
        "node_id",
        "schema_version",
    )

    def __init__(
        self,
        *,
        offset: int,
        length: int,
        header_len: int | None = None,
        artifact_id: str,
        artifact_type: str,
        artifact_version: int,
        supersedes_artifact_id: str | None,
        thread_id: str | None,
        executor: str | None,
        capability: str | None,
        status: str,
        run_id: str,
        node_id: str | None,
        schema_version: str,
    ) -> None:
        self.offset = offset
        self.length = length
        self.header_len = header_len
        self.artifact_id = artifact_id
        self.artifact_type = artifact_type
        self.artifact_version = artifact_version
        self.supersedes_artifact_id = supersedes_artifact_id
        self.thread_id = thread_id
        self.executor = executor
        self.capability = capability
        self.status = status
        self.run_id = run_id
        self.node_id = node_id
        self.schema_version = schema_version

    @classmethod
    def from_record(
        cls,
        artifact: ArtifactRecord,
        *,
        offset: int,
        length: int,
        header_len: int | None = None,
    ) -> _IndexedEntry:
        return cls(
            offset=offset,
            length=length,
            header_len=header_len,
            artifact_id=artifact.artifact_id,
            artifact_type=artifact.artifact_type,
            artifact_version=int(artifact.artifact_version),
            supersedes_artifact_id=artifact.supersedes_artifact_id,
            thread_id=artifact.thread_id,
            executor=artifact.producer.executor,
            capability=artifact.producer.capability,
            status=artifact.status,
            run_id=artifact.run_id,
            node_id=artifact.producer.node_id,
            schema_version=artifact.schema_version,
        )

    @classmethod
    def from_raw_dict(
        cls,
        row: dict,
        *,
        offset: int,
        length: int,
        header_len: int | None = None,
    ) -> _IndexedEntry:
        producer = row.get("producer")
        if not isinstance(producer, dict):
            producer = {}
        return cls(
            offset=offset,
            length=length,
            header_len=header_len,
            artifact_id=str(row.get("artifact_id") or ""),
            artifact_type=str(row.get("artifact_type") or ""),
            artifact_version=int(row.get("artifact_version") or 1),
            supersedes_artifact_id=row.get("supersedes_artifact_id") or None,
            thread_id=row.get("thread_id") or None,
            executor=producer.get("executor") or None,
            capability=producer.get("capability") or None,
            status=str(row.get("status") or "active"),
            run_id=str(row.get("run_id") or ""),
            node_id=producer.get("node_id") or None,
            schema_version=str(row.get("schema_version") or "1.0"),
        )


class _BoardIndex:
    __slots__ = ("ino", "size", "mtime_ns", "entries", "by_id")

    def __init__(self, *, ino: int = 0, size: int = 0, mtime_ns: int = 0) -> None:
        self.ino = ino
        self.size = size
        self.mtime_ns = mtime_ns
        self.entries: list[_IndexedEntry] = []
        self.by_id: dict[str, _IndexedEntry] = {}

    def append(self, entry: _IndexedEntry) -> None:
        self.entries.append(entry)
        self.by_id[entry.artifact_id] = entry


def _path_lock(path: Path) -> RLock:
    key = str(path.resolve())
    with _LOCKS_GUARD:
        return _LOCKS.setdefault(key, RLock())


def _get_cached_index(key: str) -> _BoardIndex | None:
    with _LOCKS_GUARD:
        cached = _INDEX_CACHE.get(key)
        if cached is not None:
            _INDEX_CACHE.move_to_end(key)
        return cached


def _put_cached_index(key: str, index: _BoardIndex) -> None:
    with _LOCKS_GUARD:
        _INDEX_CACHE[key] = index
        _INDEX_CACHE.move_to_end(key)
        while len(_INDEX_CACHE) > _INDEX_CACHE_MAX:
            _INDEX_CACHE.popitem(last=False)


def _evict_cached_index(key: str) -> None:
    with _LOCKS_GUARD:
        _INDEX_CACHE.pop(key, None)


_FAST_HEADER_MAX_BYTES = 8 * 1024 * 1024
_CONTENT_MARKER = b',"content":'
_CONTENT_MARKER_LEN = len(_CONTENT_MARKER)


def _find_fast_header(
    buf: bytes | bytearray,
    *,
    start_pos: int = 0,
) -> tuple[dict | None, int]:
    """Scan ``buf`` from ``start_pos`` for the true top-level ``,"content":`` marker.

    ``source_refs`` or ``metadata`` may legitimately contain nested ``,"content":``
    substrings. Looping across candidate offsets and verifying that ``buf[:marker] + "}"``
    is valid JSON containing ``artifact_id``, ``artifact_type``, and ``created_at``
    guarantees we only split at the true top-level ``content`` field.

    Returns ``(parsed_header, marker_offset)`` when found, or ``(None, next_scan_pos)``
    when not found yet (keeping a small tail overlap so chunk boundaries never split
    the marker token).
    """
    pos = max(0, start_pos)
    while True:
        marker = buf.find(_CONTENT_MARKER, pos)
        if marker == -1:
            next_pos = max(pos, len(buf) - (_CONTENT_MARKER_LEN - 1))
            return None, next_pos
        try:
            parsed = json.loads((bytes(buf[:marker]) + b"}").decode("utf-8"))
            if (
                isinstance(parsed, dict)
                and "artifact_id" in parsed
                and "artifact_type" in parsed
                and "created_at" in parsed
            ):
                parsed["content"] = {}
                return parsed, marker
        except (UnicodeDecodeError, json.JSONDecodeError):
            pass
        pos = marker + _CONTENT_MARKER_LEN


def _try_parse_fast_header(buf: bytes | bytearray) -> dict | None:
    parsed, _ = _find_fast_header(buf)
    return parsed


def _parse_header_dict_with_len(raw_line: bytes) -> tuple[dict, int | None]:
    """Parse an ArtifactRecord JSONL line without decoding a giant trailing content blob."""
    stripped = raw_line.strip()
    if len(stripped) > 4096:
        parsed, marker = _find_fast_header(stripped)
        if parsed is not None:
            return parsed, marker
    return json.loads(stripped.decode("utf-8")), None


def _parse_header_dict(raw_line: bytes) -> dict:
    parsed, _ = _parse_header_dict_with_len(raw_line)
    return parsed


def _stream_json_default(value):
    if hasattr(value, "model_dump"):
        return value.model_dump(mode="json")
    if hasattr(value, "isoformat"):
        return value.isoformat()
    raise TypeError(f"Object of type {type(value).__name__} is not JSON serializable")


_T = TypeVar("_T")


def _with_permission_retry(fn: Callable[[], _T], *, retries: int = 5, delay_seconds: float = 0.05) -> _T | None:
    last_error: Exception | None = None
    for attempt in range(retries):
        try:
            return fn()
        except PermissionError as exc:
            last_error = exc
            time.sleep(delay_seconds * (attempt + 1))
    if last_error is not None:
        raise last_error
    return None


class ArtifactBoard:
    def __init__(self, path: Path) -> None:
        self.path = path
        self._cache_key = str(path.resolve())
        self.default_thread_id: str | None = None
        self.invalidated_artifact_ids: set[str] = set()
        self._lock = _path_lock(path)

    def bind_thread(self, thread_id: str) -> None:
        self.default_thread_id = str(thread_id or "").strip() or None

    def bind_invalidated_artifacts(self, artifact_ids: list[str] | set[str]) -> None:
        """Hide stale outputs from active reads while keeping them replayable."""
        self.invalidated_artifact_ids = {
            str(artifact_id).strip()
            for artifact_id in artifact_ids
            if str(artifact_id).strip()
        }

    def _refresh_invalidated_artifacts(self) -> None:
        snapshot = parse_optional_record(read_json(self.path.parent / "execution_snapshot.json"))
        if snapshot is None:
            return
        self.invalidated_artifact_ids.update(
            str(artifact_id).strip()
            for artifact_id in parse_values(snapshot.get("invalidated_artifact_ids"))
            if str(artifact_id).strip()
        )

    def _index_lines_from(self, index: _BoardIndex, start_offset: int) -> None:
        _CHUNK_SIZE = 1024 * 1024
        _HEAD_CAPTURE = _FAST_HEADER_MAX_BYTES

        def _scan() -> None:
            with self.path.open("rb") as handle:
                handle.seek(start_offset)
                line_offset = start_offset
                line_len = 0
                head_buf = bytearray()
                overflow_buf: bytearray | None = None
                fast_header: dict | None = None
                fast_header_len: int | None = None
                scan_pos = 0

                def _flush_line() -> None:
                    nonlocal line_len, head_buf, overflow_buf, fast_header, fast_header_len, scan_pos
                    if line_len == 0:
                        return
                    row: dict | None = fast_header
                    header_len: int | None = fast_header_len
                    if row is None:
                        raw_bytes = bytes(overflow_buf if overflow_buf is not None else head_buf)
                        stripped = raw_bytes.strip()
                        if stripped:
                            row, marker = _parse_header_dict_with_len(stripped)
                            if marker is not None and raw_bytes.startswith(stripped[:1]):
                                header_len = marker
                    if row is not None:
                        index.append(
                            _IndexedEntry.from_raw_dict(
                                row,
                                offset=line_offset,
                                length=line_len,
                                header_len=header_len,
                            )
                        )
                    line_len = 0
                    head_buf.clear()
                    overflow_buf = None
                    fast_header = None
                    fast_header_len = None
                    scan_pos = 0

                while True:
                    chunk = handle.read(_CHUNK_SIZE)
                    if not chunk:
                        _flush_line()
                        break
                    pos = 0
                    chunk_len = len(chunk)
                    while pos < chunk_len:
                        nl = chunk.find(b"\n", pos)
                        end = nl + 1 if nl != -1 else chunk_len
                        seg = chunk[pos:end]
                        seg_len = len(seg)
                        if fast_header is None:
                            if overflow_buf is not None:
                                overflow_buf.extend(seg)
                            elif len(head_buf) + seg_len <= _HEAD_CAPTURE:
                                head_buf.extend(seg)
                                if head_buf.find(_CONTENT_MARKER, scan_pos) != -1:
                                    parsed, next_or_marker = _find_fast_header(
                                        head_buf, start_pos=scan_pos
                                    )
                                    if parsed is not None:
                                        fast_header = parsed
                                        fast_header_len = next_or_marker
                                    else:
                                        scan_pos = next_or_marker
                                else:
                                    scan_pos = max(scan_pos, len(head_buf) - (_CONTENT_MARKER_LEN - 1))
                            else:
                                take = _HEAD_CAPTURE - len(head_buf)
                                if take > 0:
                                    head_buf.extend(seg[:take])
                                if head_buf.find(_CONTENT_MARKER, scan_pos) != -1:
                                    parsed, next_or_marker = _find_fast_header(
                                        head_buf, start_pos=scan_pos
                                    )
                                    if parsed is not None:
                                        fast_header = parsed
                                        fast_header_len = next_or_marker
                                if fast_header is None:
                                    overflow_buf = bytearray(head_buf)
                                    overflow_buf.extend(seg[take:])
                        line_len += seg_len
                        if nl != -1:
                            finished_len = line_len
                            _flush_line()
                            line_offset += finished_len
                        pos = end

        _with_permission_retry(_scan)

    def _sync_index(self) -> _BoardIndex:
        if not self.path.exists():
            _evict_cached_index(self._cache_key)
            return _BoardIndex()
        st = self.path.stat()
        cached = _get_cached_index(self._cache_key)
        if (
            cached is not None
            and cached.ino == st.st_ino
            and cached.size == st.st_size
            and cached.mtime_ns == st.st_mtime_ns
        ):
            return cached
        if (
            cached is not None
            and cached.ino == st.st_ino
            and st.st_size > cached.size
        ):
            self._index_lines_from(cached, cached.size)
            cached.size = st.st_size
            cached.mtime_ns = st.st_mtime_ns
            return cached
        fresh = _BoardIndex(ino=st.st_ino, size=st.st_size, mtime_ns=st.st_mtime_ns)
        self._index_lines_from(fresh, 0)
        _put_cached_index(self._cache_key, fresh)
        return fresh

    def _read_entries(
        self,
        entries: list[_IndexedEntry],
        *,
        omit_content_types: set[str] | frozenset[str] | None = None,
        headers_only: bool = False,
    ) -> list[ArtifactRecord]:
        if not entries or not self.path.exists():
            return []

        def _load() -> list[ArtifactRecord]:
            loaded: list[ArtifactRecord] = []
            with self.path.open("rb") as handle:
                for entry in entries:
                    handle.seek(entry.offset)
                    skip_content = headers_only or bool(
                        omit_content_types and entry.artifact_type in omit_content_types
                    )
                    if skip_content and entry.header_len is not None and entry.header_len > 0:
                        head = handle.read(entry.header_len)
                        try:
                            parsed_head = json.loads((head + b"}").decode("utf-8"))
                            if isinstance(parsed_head, dict):
                                parsed_head["content"] = {}
                                loaded.append(ArtifactRecord.model_validate(parsed_head))
                                continue
                        except (UnicodeDecodeError, json.JSONDecodeError):
                            pass
                        handle.seek(entry.offset)
                    if skip_content and entry.length > 4096:
                        # Read only the metadata prefix when content is omitted.
                        head = handle.read(min(entry.length, _FAST_HEADER_MAX_BYTES))
                        parsed_head, marker = _find_fast_header(head)
                        if parsed_head is not None:
                            entry.header_len = marker
                            loaded.append(ArtifactRecord.model_validate(parsed_head))
                            continue
                        handle.seek(entry.offset)
                    raw_line = handle.read(entry.length)
                    stripped = raw_line.strip()
                    if not stripped:
                        continue
                    parsed = json.loads(stripped.decode("utf-8"))
                    if skip_content and isinstance(parsed, dict):
                        parsed["content"] = {}
                    loaded.append(ArtifactRecord.model_validate(parsed))
            return loaded

        return _with_permission_retry(_load) or []

    def add(self, artifact: ArtifactRecord) -> ArtifactRecord:
        return self.add_many([artifact])[0]

    def add_many(self, artifacts: list[ArtifactRecord]) -> list[ArtifactRecord]:
        """Validate and append one node's output batch under one Board lock."""
        if not artifacts:
            return []
        if self.default_thread_id:
            artifacts = [
                item.model_copy(update={"thread_id": self.default_thread_id})
                if not str(item.thread_id or "").strip()
                else item
                for item in artifacts
            ]
        with self._lock:
            prepared = [self._prepare(item) for item in artifacts]
            index = self._sync_index()
            normalized = self._normalize_batch(prepared, index.by_id)
            self.path.parent.mkdir(parents=True, exist_ok=True)
            encoder = json.JSONEncoder(
                ensure_ascii=False,
                separators=(",", ":"),
                default=_stream_json_default,
            )
            with self.path.open("ab") as handle:
                for artifact in normalized:
                    offset = handle.tell()
                    # Stream artifact.content directly so large snapshot payloads
                    # are never deep-copied by model_dump or concatenated into a
                    # single multi-hundred-MB string in memory.
                    envelope = artifact.model_dump(mode="json", exclude={"content"})
                    prefix = encoder.encode(envelope)
                    # Strip trailing '}' and splice "content":<streamed json>}\n
                    prefix_bytes = prefix[:-1].encode("utf-8")
                    handle.write(prefix_bytes)
                    handle.write(_CONTENT_MARKER if len(prefix) > 2 else b'"content":')
                    for chunk in encoder.iterencode(artifact.content):
                        handle.write(chunk.encode("utf-8"))
                    handle.write(b"}\n")
                    end_offset = handle.tell()
                    index.append(
                        _IndexedEntry.from_record(
                            artifact,
                            offset=offset,
                            length=end_offset - offset,
                            header_len=len(prefix_bytes) if len(prefix) > 2 else None,
                        )
                    )
            st = self.path.stat()
            index.ino = st.st_ino
            index.size = st.st_size
            index.mtime_ns = st.st_mtime_ns
            _put_cached_index(self._cache_key, index)
            return normalized

    @staticmethod
    def _normalize_batch(
        artifacts: list[ArtifactRecord],
        existing: dict[str, ArtifactRecord | _IndexedEntry],
    ) -> list[ArtifactRecord]:
        batch_ids = {item.artifact_id for item in artifacts}
        if len(batch_ids) != len(artifacts):
            raise ValueError("artifact batch contains duplicate artifact IDs")
        known_ids = set(existing) | batch_ids
        normalized: list[ArtifactRecord] = []
        for artifact in artifacts:
            if artifact.supersedes_artifact_id:
                previous = existing.get(artifact.supersedes_artifact_id)
                if previous is None:
                    raise ValueError(
                        f"unknown superseded artifact: {artifact.supersedes_artifact_id}"
                    )
                if previous.artifact_type != artifact.artifact_type:
                    raise ValueError("an artifact can only supersede the same artifact type")
                if artifact.artifact_version <= previous.artifact_version:
                    artifact = artifact.model_copy(
                        update={"artifact_version": previous.artifact_version + 1}
                    )
            for parent_id in artifact.parent_artifact_ids:
                if parent_id not in known_ids:
                    raise ValueError(f"unknown parent artifact: {parent_id}")
            normalized.append(artifact)
        return normalized

    def _read_all(self) -> list[ArtifactRecord]:
        index = self._sync_index()
        return self._read_entries(index.entries)

    @staticmethod
    def _prepare(artifact: ArtifactRecord) -> ArtifactRecord:
        hasher = hashlib.sha256()
        encoder = json.JSONEncoder(
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
        )
        for chunk in encoder.iterencode(artifact.content):
            hasher.update(chunk.encode("utf-8"))
        content_hash = hasher.hexdigest()
        producer = artifact.producer
        if not producer.responsibility_node_id:
            producer = producer.model_copy(
                update={
                    "responsibility_node_id": producer.node_id
                    or producer.executor
                    or "task_intake"
                }
            )
        risk_flags = list(artifact.risk_flags)
        confidence = artifact.confidence
        if confidence is None:
            confidence = 0.5
            if "confidence_defaulted" not in risk_flags:
                risk_flags.append("confidence_defaulted")
        return artifact.model_copy(
            update={
                "content_hash": content_hash,
                "producer": producer,
                "confidence": confidence,
                "risk_flags": risk_flags,
            }
        )

    def count(
        self,
        *,
        thread_id: str | None | object = _UNSET,
        artifact_type: str | None = None,
        status: str | None = None,
        include_invalidated: bool = False,
    ) -> int:
        """Count matching artifacts using the cached byte-offset index without reading payloads."""
        self._refresh_invalidated_artifacts()
        with self._lock:
            index = self._sync_index()
            superseded_ids = {
                entry.supersedes_artifact_id
                for entry in index.entries
                if entry.supersedes_artifact_id
            }
            effective_thread_id = (
                self.default_thread_id
                if thread_id is _UNSET
                else str(thread_id or "").strip() or None
            )
            total = 0
            for entry in index.entries:
                if effective_thread_id is not None and entry.thread_id != effective_thread_id:
                    continue
                if artifact_type is not None and entry.artifact_type != artifact_type:
                    continue
                if status is not None and entry.status != status:
                    continue
                if status == "active" and entry.artifact_id in superseded_ids:
                    continue
                if (
                    status == "active"
                    and entry.artifact_id in self.invalidated_artifact_ids
                    and not include_invalidated
                ):
                    continue
                total += 1
            return total

    def list_artifact_headers(
        self,
        *,
        thread_id: str | None | object = _UNSET,
        artifact_type: str | None = None,
        artifact_types: set[str] | frozenset[str] | None = None,
        executor: str | None = None,
        capability: str | None = None,
        status: str | None = None,
        run_id: str | None = None,
        node_id: str | None = None,
        schema_version: str | None = None,
        include_invalidated: bool = False,
    ) -> list[ArtifactRecord]:
        return self.list_artifacts(
            thread_id=thread_id,
            artifact_type=artifact_type,
            artifact_types=artifact_types,
            executor=executor,
            capability=capability,
            status=status,
            run_id=run_id,
            node_id=node_id,
            schema_version=schema_version,
            include_invalidated=include_invalidated,
            headers_only=True,
        )

    def list_artifacts(
        self,
        *,
        thread_id: str | None | object = _UNSET,
        artifact_type: str | None = None,
        artifact_types: set[str] | frozenset[str] | None = None,
        executor: str | None = None,
        capability: str | None = None,
        status: str | None = None,
        run_id: str | None = None,
        node_id: str | None = None,
        schema_version: str | None = None,
        include_invalidated: bool = False,
        omit_content_types: set[str] | frozenset[str] | None = None,
        headers_only: bool = False,
    ) -> list[ArtifactRecord]:
        self._refresh_invalidated_artifacts()
        with self._lock:
            index = self._sync_index()
            superseded_ids = {
                entry.supersedes_artifact_id
                for entry in index.entries
                if entry.supersedes_artifact_id
            }
            effective_thread_id = (
                self.default_thread_id
                if thread_id is _UNSET
                else str(thread_id or "").strip() or None
            )
            matched: list[_IndexedEntry] = []
            for entry in index.entries:
                if effective_thread_id is not None and entry.thread_id != effective_thread_id:
                    continue
                if artifact_type is not None and entry.artifact_type != artifact_type:
                    continue
                if artifact_types is not None and entry.artifact_type not in artifact_types:
                    continue
                if executor is not None and entry.executor != executor:
                    continue
                if capability is not None and entry.capability != capability:
                    continue
                if status is not None and entry.status != status:
                    continue
                if status == "active" and entry.artifact_id in superseded_ids:
                    continue
                if (
                    status == "active"
                    and entry.artifact_id in self.invalidated_artifact_ids
                    and not include_invalidated
                ):
                    continue
                if run_id is not None and entry.run_id != run_id:
                    continue
                if node_id is not None and entry.node_id != node_id:
                    continue
                if schema_version is not None and entry.schema_version != schema_version:
                    continue
                matched.append(entry)
            return self._read_entries(
                matched,
                omit_content_types=omit_content_types,
                headers_only=headers_only,
            )

    def read_bundle_collection_header(
        self,
        *,
        thread_id: str | None | object = _UNSET,
    ) -> dict[str, object] | None:
        """Read only the small ``collection`` block of the latest active stock_snapshot_bundle."""
        self._refresh_invalidated_artifacts()
        with self._lock:
            index = self._sync_index()
            superseded_ids = {
                entry.supersedes_artifact_id
                for entry in index.entries
                if entry.supersedes_artifact_id
            }
            effective_thread_id = (
                self.default_thread_id
                if thread_id is _UNSET
                else str(thread_id or "").strip() or None
            )
            target_entry: _IndexedEntry | None = None
            for entry in reversed(index.entries):
                if entry.artifact_type != "stock_snapshot_bundle":
                    continue
                if entry.status != "active":
                    continue
                if entry.artifact_id in superseded_ids or entry.artifact_id in self.invalidated_artifact_ids:
                    continue
                if effective_thread_id is not None and entry.thread_id != effective_thread_id:
                    continue
                target_entry = entry
                break
            if target_entry is None or not self.path.exists():
                return None

            def _load_collection() -> dict[str, object] | None:
                tail_bytes = min(target_entry.length, 65536)
                with self.path.open("rb") as handle:
                    handle.seek(target_entry.offset + max(0, target_entry.length - tail_bytes))
                    tail = handle.read(tail_bytes)
                idx = tail.rfind(b'"collection":')
                if idx == -1:
                    return None
                snippet = tail[idx + len(b'"collection":') :].decode("utf-8", errors="replace").lstrip()
                try:
                    collection, _ = json.JSONDecoder().raw_decode(snippet)
                except json.JSONDecodeError:
                    return None
                collection = parse_optional_record(collection)
                if collection is None:
                    return None
                return {
                    "artifact_id": target_entry.artifact_id,
                    "artifact_type": "stock_snapshot_bundle",
                    "status": "active",
                    "content": {"collection": collection},
                }

            return _with_permission_retry(_load_collection)

    def get(self, artifact_id: str) -> ArtifactRecord | None:
        with self._lock:
            index = self._sync_index()
            entry = index.by_id.get(artifact_id)
            if entry is None:
                return None
            rows = self._read_entries([entry])
            return rows[0] if rows else None

    def get_header(self, artifact_id: str) -> ArtifactRecord | None:
        with self._lock:
            index = self._sync_index()
            entry = index.by_id.get(artifact_id)
            if entry is None:
                return None
            rows = self._read_entries([entry], headers_only=True)
            return rows[0] if rows else None

    def resolve(self, artifact_ids: list[str]) -> list[ArtifactRecord]:
        artifacts: list[ArtifactRecord] = []
        for artifact_id in artifact_ids:
            artifact = self.get(artifact_id)
            if artifact is None:
                raise KeyError(f"unknown artifact: {artifact_id}")
            artifacts.append(artifact)
        return artifacts

    def lineage(self, artifact_id: str) -> list[ArtifactRecord]:
        root = self.get(artifact_id)
        if root is None:
            raise KeyError(f"unknown artifact: {artifact_id}")
        resolved: list[ArtifactRecord] = []
        seen: set[str] = set()
        stack = list(root.parent_artifact_ids)
        while stack:
            parent_id = stack.pop()
            if parent_id in seen:
                continue
            seen.add(parent_id)
            parent = self.get(parent_id)
            if parent is None:
                raise ValueError(f"broken artifact lineage: {artifact_id}->{parent_id}")
            resolved.append(parent)
            stack.extend(parent.parent_artifact_ids)
        return resolved


__all__ = ["ArtifactBoard"]
