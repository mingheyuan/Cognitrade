"""Atomic decisions across all open field conflicts for one candidate set."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from research_system.common.timeutil import as_aware_utc
from research_system.market_data.models import MarketDataConflict, MarketDataSnapshot
from research_system.market_data.repository import MarketDataRepository
from research_system.market_data.service_inputs import MarketDataServiceError


@dataclass(frozen=True)
class ConflictDecision:
    action: str
    selected: object
    manual_value: object
    reason: object

    @classmethod
    def from_request(cls, request: Mapping[str, Any]) -> ConflictDecision:
        resolution = str(request.get("resolution") or "")
        selected = request.get("selected_snapshot_id")
        if resolution == "select_candidate" and not selected:
            raise MarketDataServiceError(
                "conflict_selection_missing",
                "选择候选快照时必须提供 selected_snapshot_id",
            )
        if resolution == "manual_override":
            raise MarketDataServiceError(
                "conflict_manual_snapshot_required",
                "人工覆盖必须先录入带 B 级证据的新快照，再选择该快照解决冲突",
                status_code=422,
            )
        return cls(
            resolution, selected, request.get("manual_value"), request.get("reason")
        )

    def apply(
        self, repository: MarketDataRepository, conflict_id: str, actor_id: str
    ) -> MarketDataConflict:
        payload: dict[str, object] = {
            "action": self.action,
            "selected_snapshot_id": self.selected,
            "manual_value": self.manual_value,
            "reason": str(self.reason or ""),
        }
        session = repository.session
        original = session.get(MarketDataConflict, conflict_id)
        if original is None:
            raise KeyError(conflict_id)
        scope = _lock_conflict_scope(session, original)
        current = next((item for item in scope if item.id == conflict_id), None)
        if current is None:
            raise KeyError(conflict_id)
        if self.action == "select_candidate":
            ids = _parse_candidate_ids(current)
            winner = str(self.selected)
            _verify_selection(current, ids, winner)
            if current.status != "open":
                return current
            candidates = _conflict_candidate_snapshots(session, current, ids)
            if candidates[winner].revoked_at is not None:
                raise MarketDataServiceError(
                    "conflict_candidate_revoked",
                    "不能选择已经撤销的候选快照",
                    status_code=409,
                )
            revoke_reason = f"字段冲突 {conflict_id} 已选择另一候选：{self.reason}"
        elif self.action == "mark_invalid":
            if current.status != "open":
                return current
            ids = _parse_candidate_ids(current)
            invalid = str(current.snapshot_id or "")
            winner = _remaining_candidate(session, current, ids, invalid)
            payload.update(selected_snapshot_id=winner, invalid_snapshot_id=invalid)
            revoke_reason = f"字段冲突 {conflict_id} 被标记无效：{self.reason}"
        else:
            return repository.resolve_conflict(
                conflict_id, resolution=payload, resolved_by=actor_id
            )

        # Claim the entire fact before revoking any candidate. All fields in the
        # locked set must agree even when concurrent requests enter via different IDs.
        related_ids = [
            item.id
            for item in scope
            if item.status == "open"
            and (item.id == conflict_id or _parse_candidate_ids(item) == ids)
        ]
        payload["resolved_conflict_ids"] = related_ids
        resolved = repository.resolve_conflicts_atomically(
            related_ids, resolution=payload, resolved_by=actor_id
        )
        for loser in sorted(ids - {winner}):
            repository.revoke_snapshot(
                loser,
                reason=revoke_reason,
                revoked_by=actor_id,
                superseded_by_id=winner,
            )
        return next((item for item in resolved if item.id == current.id), current)


def _verify_selection(current: MarketDataConflict, ids: set[str], winner: str) -> None:
    if winner not in ids:
        raise MarketDataServiceError(
            "conflict_candidate_invalid",
            "selected_snapshot_id 不属于该冲突的候选集合",
            status_code=422,
        )
    previous = str((current.resolution_json or {}).get("selected_snapshot_id") or "")
    if current.status != "open" and previous and previous != winner:
        raise MarketDataServiceError(
            "conflict_winner_immutable",
            "该事实冲突已完成整快照决议，不能反向选择另一候选",
            status_code=409,
        )


def _remaining_candidate(
    session: Session,
    current: MarketDataConflict,
    ids: set[str],
    invalid: str,
) -> str:
    if not invalid or invalid not in ids:
        raise MarketDataServiceError(
            "conflict_candidate_invalid",
            "待淘汰快照不属于该冲突的候选集合",
            status_code=422,
        )
    candidates = _conflict_candidate_snapshots(session, current, ids)
    others = ids - {invalid}
    if len(others) != 1:
        raise MarketDataServiceError(
            "conflict_mark_invalid_ambiguous",
            "整快照 mark_invalid 必须恰好保留一个候选赢家",
            status_code=409,
        )
    winner = next(iter(others))
    if candidates[winner].revoked_at is not None:
        raise MarketDataServiceError(
            "conflict_candidate_revoked",
            "冲突对手快照已经撤销，不能作为 mark_invalid 后的赢家",
            status_code=409,
        )
    return winner


def _parse_candidate_ids(row: MarketDataConflict) -> set[str]:
    return {
        candidate_id
        for item in (row.candidate_values_json or [])
        if isinstance(item, Mapping)
        and (candidate_id := str(item.get("candidate_id") or ""))
    }


def _conflict_candidate_snapshots(
    session: Session,
    conflict: MarketDataConflict,
    candidate_ids: set[str],
) -> dict[str, MarketDataSnapshot]:
    rows = list(
        session.scalars(
            select(MarketDataSnapshot)
            .where(MarketDataSnapshot.id.in_(sorted(candidate_ids)))
            .order_by(MarketDataSnapshot.id)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
    )
    candidates = {row.id: row for row in rows}
    first = next(iter(candidates.values()))
    fact_scope = (
        conflict.symbol,
        conflict.market,
        conflict.dimension,
        conflict.as_of_date,
        first.contract_version,
        first.source_priority,
        as_aware_utc(first.effective_at),
    )
    for candidate in candidates.values():
        candidate_scope = (
            candidate.symbol,
            candidate.market,
            candidate.dimension,
            candidate.as_of_date,
            candidate.contract_version,
            candidate.source_priority,
            as_aware_utc(candidate.effective_at),
        )
        if candidate_scope != fact_scope:
            raise ValueError(
                "conflict candidates do not describe the same effective fact"
            )
    return candidates


def _lock_conflict_scope(
    session: Session,
    current: MarketDataConflict,
) -> list[MarketDataConflict]:
    # Lock the entire logical fact scope in a stable order before re-reading
    # status/winner. Requests entering through different field-conflict IDs
    # therefore serialize on PostgreSQL instead of revoking opposite winners.
    return list(
        session.scalars(
            select(MarketDataConflict)
            .where(
                MarketDataConflict.symbol == current.symbol,
                MarketDataConflict.market == current.market,
                MarketDataConflict.dimension == current.dimension,
                MarketDataConflict.as_of_date == current.as_of_date,
            )
            .order_by(MarketDataConflict.id)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
    )
