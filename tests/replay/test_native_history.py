"""Replay the quantitative projection of the frozen reports, one stock at a time."""

from __future__ import annotations

import hashlib
import json
import lzma
from collections import Counter
from importlib import import_module
from pathlib import Path
from typing import Any

from domain_packs.finance_ashare.subagents.uzi_392_native_methods import build_uzi_raw
from domain_packs.finance_ashare.subagents.uzi_methodology import build_features
from domain_packs.finance_ashare.subagents.uzi_recovery import content_hash
from tests.replay.export_native import project_reference, project_stock


def check_stock(case: dict[str, Any]) -> None:
    manifest = case["manifest"]
    symbol = case["symbol"]
    expected = case["expected"]
    key = (manifest["as_of_date"], symbol)
    rows = project_stock(manifest, symbol, case["sources"])
    slots = project_reference(manifest, symbol, rows)
    assert len(slots["snapshots"]) == 22, key
    assert content_hash(slots) == expected["projection_hash"], key
    raw = build_uzi_raw(slots["snapshots"], symbol)
    assert content_hash(raw) == expected["raw_hash"], key
    assert content_hash(build_features(rows, symbol)) == expected["features_hash"], key
    scores = import_module("lib.pipeline.score_fns").score_dimensions(raw)
    assert scores == expected["scores"], key


def test_native_projection_features_and_scores() -> None:
    path = Path(__file__).parent / "fixtures" / "native.jsonl.xz"
    assert hashlib.sha256(path.read_bytes()).hexdigest() == (
        "5e6700cfcbf129809f4d3f68af414a4ed5a740149fa8eacfcbdf96945c209219"
    )
    daily: Counter[str] = Counter()
    score_dates = set()
    with lzma.open(path, "rb") as stream:
        for line in stream:
            case = json.loads(line)
            check_stock(case)
            day = case["manifest"]["as_of_date"]
            daily[day] += 1
            if case["symbol"] == "688256.SH":
                score_dates.add(day)
    assert len(score_dates) == 20
    assert {day for day, count in daily.items() if count == 10} == {
        "2026-11-09",
        "2026-11-30",
        "2026-12-02",
    }
