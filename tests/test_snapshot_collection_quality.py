from __future__ import annotations

from typing import Any

import pytest

from domain_packs.finance_ashare.tools.snapshots.quality import (
    normalize_snapshot_quality,
    summarize_collection_quality,
)
from domain_packs.finance_ashare.tools.snapshots.recovery import (
    RecoveryStages,
    parse_recovery_summary,
    select_recovery_inputs,
)


@pytest.mark.parametrize(
    ("statuses", "status", "degraded"),
    [
        ([], "no_data", True),
        (["available"], "available", False),
        (["data_gap", "available"], "degraded", True),
        (["data_gap", "parse_failed", "rate_limited"], "rate_limited", True),
        (["provider_unavailable", "degraded"], "degraded", True),
        (["assumption_only"], "no_data", True),
    ],
)
def test_collection_status_precedence(
    statuses: list[str], status: str, degraded: bool
) -> None:
    rows = [
        normalize_snapshot_quality(
            {"snapshot_type": "notice", "quality_status": item, "degrade_reason": "one"}
        )
        for item in statuses
    ]
    quality = summarize_collection_quality(rows)
    assert quality.status == status
    assert quality.degraded is degraded
    assert quality.types == (["notice"] if rows else [])
    assert sum(quality.counts.values()) == len(rows)
    assert quality.reasons == (["one"] if rows and degraded else [])


def test_root_failure_excludes_other_dimensions_of_the_same_symbol() -> None:
    raw: list[dict[str, object]] = [
        {"symbol": "a", "facts": {"_uzi_symbol_route_failed": True}},
        {"symbol": "a", "snapshot_type": "notice"},
        {"symbol": "b", "snapshot_type": "sector"},
    ]
    rows = [normalize_snapshot_quality(row) for row in raw]
    inputs, symbols = select_recovery_inputs(rows, ["a", "b"])
    assert symbols == ["b"]
    assert inputs == [rows[2]]


def test_missing_native_payload_uses_strict_exhaustion_receipt() -> None:
    stages = RecoveryStages.disabled("lite", "native_uzi_payload_unavailable")
    assert stages.strict["exhausted"] is True
    assert stages.strict["exhausted_reason"] == "native_uzi_payload_unavailable"
    assert "exhausted" not in stages.qualitative
    assert (
        "exhausted"
        not in RecoveryStages.disabled("lite", "standalone_uzi_command").strict
    )


def test_attempt_order_and_aggregate_counts_are_stable() -> None:
    strict = {
        "attempted": 1,
        "succeeded": 1,
        "failed": 0,
        "attempts": [{"stage": "strict"}],
    }
    rows = [
        {
            "symbol": "a",
            "facts": {
                "_uzi_recovery": {"status": "available", "source": "official"},
                "_uzi_playwright_recovery": {
                    "status": "error",
                    "trigger_reason": "no source",
                },
            },
        }
    ]
    summary: dict[str, Any] = parse_recovery_summary(rows, strict=strict)
    assert [a["stage"] for a in summary["attempts"]] == [
        "strict",
        "mx_ddgs",
        "playwright",
    ]
    assert (summary["attempted"], summary["succeeded"], summary["failed"]) == (3, 2, 1)
