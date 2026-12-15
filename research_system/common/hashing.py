"""Byte-stable strategy identities and SHA-256 checks for evidence inputs."""

from __future__ import annotations

import hashlib
import json
import re
from pathlib import Path

_SHA256 = re.compile(r"[0-9a-f]{64}")


def stable_json(value: object) -> str:
    """The exact spelling of persisted strategy inputs is part of their identity."""
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), default=str)


def content_hash(value: object) -> str:
    return hashlib.sha256(stable_json(value).encode("utf-8")).hexdigest()


def file_sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def is_plain_sha256(value: object) -> bool:
    """Profile receipts require an exact JSON string, excluding str subclasses."""
    return type(value) is str and _SHA256.fullmatch(value) is not None


def parse_sha256(value: object) -> str | None:
    """Optional suggestion metadata can include a string subclass."""
    return value if isinstance(value, str) and _SHA256.fullmatch(value) else None
