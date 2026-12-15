"""JSON Lines storage shared by the run log and the memory service."""

from __future__ import annotations

import json
import time
from pathlib import Path


def append_jsonl(path: Path, item: dict[str, object]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as handle:
        handle.write(json.dumps(item, ensure_ascii=True))
        handle.write("\n")


def read_jsonl(path: Path) -> list[dict[str, object]]:
    if not path.exists():
        return []
    # Keep the five permission-error delays used when another writer holds the file.
    attempt = 0
    while True:
        try:
            rows: list[dict[str, object]] = []
            with path.open("r", encoding="utf-8") as handle:
                for line in handle:
                    line = line.strip()
                    if line:
                        rows.append(json.loads(line))
        except PermissionError:
            attempt += 1
            time.sleep(0.05 * attempt)
            if attempt == 5:
                raise
        else:
            return rows
