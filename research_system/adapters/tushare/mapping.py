"""TuShare ticker syntax and SDK response records."""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from typing import Any

from research_system.adapters.akshare.mapping import normalize_value


def tushare_code(symbol: str) -> str:
    explicit = str(symbol).strip().upper()
    if "." in explicit:
        code, exchange = explicit.rsplit(".", 1)
        if code.isdigit() and len(code) == 6 and exchange in {"SH", "SZ", "BJ"}:
            return f"{code}.{exchange}"
    raw = str(symbol).lower().replace("sh", "").replace("sz", "").replace("bj", "").replace(".", "")[-6:]
    exchange = "BJ" if raw.startswith(("4", "8", "920")) else "SH" if raw.startswith(("5", "6", "9")) else "SZ"
    return f"{raw}.{exchange}"


def frame_records(frame: Any) -> list[dict[str, object]]:
    # The SDK can return a non-tabular empty response without pandas' empty attribute.
    if frame is None or getattr(frame, "empty", True):
        return []
    rows: Iterable[Mapping[object, object]] = frame.to_dict("records")
    return [{str(key): normalize_value(value) for key, value in row.items()} for row in rows]


__all__ = ["frame_records", "tushare_code"]
