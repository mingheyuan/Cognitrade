"""JSON files shared by filesystem leases and runtime storage."""

from __future__ import annotations

import json
import time
from collections.abc import Iterable
from pathlib import Path
from tempfile import NamedTemporaryFile

from .failures import record_runtime_failure


def write_json(path: Path, item: object, *, compact: bool = False) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with NamedTemporaryFile("w", encoding="utf-8", dir=path.parent, delete=False) as handle:
        if compact:
            json.dump(item, handle, ensure_ascii=False, separators=(",", ":"))
        else:
            json.dump(item, handle, ensure_ascii=True, indent=2)
        handle.write("\n")
        temp_path = Path(handle.name)
    _replace_with_retry(temp_path, path)


def read_json(path: Path) -> object:
    if not path.exists():
        return None
    content = _read_text_with_retry(path).strip()
    if not content:
        return None
    try:
        value: object = json.loads(content)
    except json.JSONDecodeError as exc:
        # A corrupt lease must remain distinguishable from a valid object on disk.
        record_runtime_failure("storage.read_json.decode", exc)
        return None
    return value


def write_json_array(path: Path, rows: Iterable[object]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with NamedTemporaryFile("w", encoding="utf-8", dir=path.parent, delete=False) as handle:
        json.dump(list(rows), handle, ensure_ascii=True, indent=2)
        handle.write("\n")
        temp_path = Path(handle.name)
    _replace_with_retry(temp_path, path)


def _replace_with_retry(temp_path: Path, target_path: Path, retries: int = 5, delay_seconds: float = 0.05) -> None:
    last_error: Exception | None = None
    for attempt in range(retries):
        try:
            temp_path.replace(target_path)
        except PermissionError as exc:
            last_error = exc
            time.sleep(delay_seconds * (attempt + 1))
        else:
            return

    try:
        content = temp_path.read_text(encoding="utf-8")
        with target_path.open("w", encoding="utf-8") as handle:
            handle.write(content)
        temp_path.unlink(missing_ok=True)
    except (OSError, UnicodeError) as exc:
        # Retain both the original rename failure and the failed copy for diagnosis.
        if last_error is not None:
            raise last_error from exc
        raise


def _read_text_with_retry(path: Path) -> str:
    attempt = 0
    while True:
        try:
            with path.open("r", encoding="utf-8") as handle:
                return handle.read()
        except PermissionError:
            attempt += 1
            time.sleep(0.05 * attempt)
            if attempt == 5:
                raise
