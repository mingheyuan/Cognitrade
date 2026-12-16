"""Raw provider cache partitions. These are distinct from frozen report inputs."""

from __future__ import annotations

import hashlib
import json
import logging
from collections.abc import Callable, Mapping
from collections.abc import Set as AbstractSet
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, Protocol, TypedDict

from research_system.common.records import parse_required_record
from research_system.runtime.storage.jsonl import read_json, write_json

from .quality import normalize_json_value, parse_snapshot_quality

_LOGGER = logging.getLogger(__name__)

_SNAPSHOT_CACHE_TTLS = {
    "market": 3600,
    "capital_flow": 3600,
    "sentiment": 3600,
    "lhb": 3600,
    "kline": 3600,
    "fundamental": 86400,
    "notice": 86400,
    "events": 86400,
    "sector": 86400,
    "policy": 86400,
    "fund_holders": 90 * 86400,
    "similar_stocks": 86400,
}
_DEFAULT_SNAPSHOT_CACHE_TTL = 43200
_SNAPSHOT_CACHE_SCHEMA_VERSIONS = {
    "policy": "native-policy-topics-pit-v1+full-query-cache-v2",
    "governance": "controller-pledge-v2+chairman-disclosures-v2",
    "market": "valuation-history-v2",
    "fundamental": "financial-history-v3",
    "kline": "kline-550-v2",
    "peers": "global-peers-v2",
    "materials": "uzi-industry-materials-v2",
    "futures": "candidate-material-inventory-two-day-trend-v6",
    "capital_flow": "capital-main-flow-columns-v7",
}
_UZI_NATIVE_SNAPSHOT_CACHE_SCHEMA_VERSION = "uzi-3.9.4-native-raw-v1+quality-v3-native+tushare-priority-v3"
_SNAPSHOT_PROVIDER_HINTS = {
    "market": "akshare",
    "fundamental": "akshare",
    "notice": "cninfo",
    "capital_flow": "akshare",
    "sentiment": "akshare",
    "events": "akshare",
    "lhb": "akshare",
    "sector": "akshare",
    "policy": "cninfo",
    "fund_holders": "akshare",
    "similar_stocks": "akshare",
}


class CacheContext(TypedDict):
    cache_layer: str
    domain_id: str
    artifact_type: str
    snapshot_type: str
    provider: str
    schema_version: str
    target: str
    profile: str


def _partition_path(root: Path, context: CacheContext) -> Path:
    # Existing file names hash ASCII-escaped JSON, including non-ASCII query targets.
    payload = json.dumps(context, sort_keys=True, separators=(",", ":"), ensure_ascii=True)
    digest = hashlib.sha256(payload.encode("utf-8")).hexdigest()
    return Path(root) / "finance_ashare" / "snapshot_partitions" / f"{digest}.json"


def _parse_expiry(value: object) -> datetime | None:
    try:
        expires_at = datetime.fromisoformat(str(value))
    except ValueError as exc:
        # No trustworthy lifetime means the partition cannot be reused.
        _LOGGER.warning("snapshot cache expiry invalid type=%s", type(exc).__name__)
        return None
    if expires_at.tzinfo is None:
        expires_at = expires_at.replace(tzinfo=UTC)
    return expires_at


def _parse_profile(profile: str | None) -> str:
    # The empty string is part of the persisted partition identity.
    return profile.strip().lower() if profile is not None else ""


@dataclass(frozen=True, slots=True)
class SnapshotCache:
    fetchers: Mapping[str, str]
    uses_resume_cache: Callable[[str], bool]

    def context(self, *, snapshot_type: str, target: str, profile: str | None) -> CacheContext:
        version = _SNAPSHOT_CACHE_SCHEMA_VERSIONS.get(snapshot_type, "1")
        if snapshot_type in self.fetchers:
            version = f"{version}+{_UZI_NATIVE_SNAPSHOT_CACHE_SCHEMA_VERSION}"
        return {
            "cache_layer": "provider_raw",
            "domain_id": "finance_ashare",
            "artifact_type": "snapshot",
            "snapshot_type": snapshot_type,
            "provider": _SNAPSHOT_PROVIDER_HINTS.get(snapshot_type, snapshot_type),
            "schema_version": version,
            "target": str(target).strip(),
            "profile": "" if self.uses_resume_cache(snapshot_type) else _parse_profile(profile),
        }

    def path(
        self, *, cache_root: Path | None, snapshot_type: str, target: str, profile: str | None,
    ) -> Path | None:
        if cache_root is None:
            return None
        context = self.context(snapshot_type=snapshot_type, target=target, profile=profile)
        return _partition_path(cache_root, context)

    def load(
        self, *, cache_root: Path | None, snapshot_type: str, target: str, profile: str | None,
        allow_expired: bool = False,
    ) -> dict[str, Any] | None:
        if cache_root is None:
            return None
        context = self.context(snapshot_type=snapshot_type, target=target, profile=profile)
        payload = read_json(_partition_path(cache_root, context))
        if not isinstance(payload, dict) or payload.get("cache_layer") != "provider_raw":
            return None
        snapshot = payload.get("snapshot")
        if not isinstance(snapshot, dict) or payload.get("cache_context") != context:
            return None
        expires_at = _parse_expiry(payload.get("expires_at"))
        if expires_at is None or (expires_at <= datetime.now(UTC) and not allow_expired):
            return None
        # Expired resume data still has to meet the same quality requirement.
        if parse_snapshot_quality(snapshot) != "available":
            return None
        return dict(snapshot)

    def save(
        self, *, cache_root: Path | None, snapshot_type: str, target: str, profile: str | None,
        snapshot: dict[str, Any],
    ) -> None:
        if cache_root is None:
            return
        context = self.context(snapshot_type=snapshot_type, target=target, profile=profile)
        path = _partition_path(cache_root, context)
        safe_snapshot = parse_required_record(normalize_json_value(snapshot), lambda: TypeError("snapshot cache payload must normalize to an object"))
        now = datetime.now(UTC)
        ttl = _SNAPSHOT_CACHE_TTLS.get(snapshot_type, _DEFAULT_SNAPSHOT_CACHE_TTL)
        write_json(
            path,
            {
                "cache_layer": context["cache_layer"],
                "domain_id": context["domain_id"],
                "artifact_type": context["artifact_type"],
                "snapshot_type": snapshot_type,
                "provider": context["provider"],
                "schema_version": context["schema_version"],
                "profile": _parse_profile(profile) or None,
                "cache_context": context,
                "created_at": now.isoformat(),
                "expires_at": (now + timedelta(seconds=ttl)).isoformat(),
                "quality_status": parse_snapshot_quality(safe_snapshot),
                "snapshot": safe_snapshot,
            },
        )


class SnapshotLoader(Protocol):
    def __call__(
        self,
        *,
        cache_root: Path | None,
        snapshot_type: str,
        target: str,
        profile: str | None,
        allow_expired: bool,
    ) -> dict[str, object] | None: ...


class SnapshotWriter(Protocol):
    def __call__(
        self,
        *,
        cache_root: Path | None,
        snapshot_type: str,
        target: str,
        profile: str | None,
        snapshot: dict[str, object],
    ) -> None: ...


@dataclass
class SnapshotResults:
    total: int
    cache_root: Path | None
    profile: str | None
    fixed_symbols: AbstractSet[str]
    bind_failure: Callable[[dict[str, object]], dict[str, object]]
    progress: Callable[[dict[str, object]], None] | None
    native: Callable[[str], bool]
    resume: Callable[[str], bool]
    load: SnapshotLoader
    save: SnapshotWriter
    rows: dict[int, dict[str, object]] = field(default_factory=dict, init=False)

    def emit_progress(self, phase: str, kind: str) -> None:
        if self.progress is not None:
            self.progress(
                {
                    "phase": phase,
                    "snapshot_type": kind,
                    "completed": len(self.rows),
                    "total": self.total,
                }
            )

    def _can_cache(self, symbol: str, kind: str) -> bool:
        # Fixed revisions never read or populate the unbound provider cache.
        # UZI resumes numbered dimensions, excluding basic and both bonus tasks.
        return symbol not in self.fixed_symbols and (
            not self.native(kind) or self.resume(kind)
        )

    def reuse(self, position: int, symbol: str, kind: str) -> bool:
        if not self._can_cache(symbol, kind):
            return False
        cached = self.load(
            cache_root=self.cache_root,
            snapshot_type=kind,
            target=symbol,
            profile=self.profile,
            allow_expired=self.resume(kind),
        )
        if cached is None:
            return False
        self.rows[position] = cached
        self.emit_progress("cache_hit", kind)
        return True

    def store(
        self, position: int, symbol: str, kind: str, result: dict[str, object]
    ) -> None:
        row = self.bind_failure(result)
        # Entity ownership stays with the requested symbol even when the
        # provider uses the canonical ticker from the basic snapshot.
        if self.native(kind) and row.get("symbol") != symbol:
            row = {**row, "symbol": symbol}
        self.rows[position] = row
        if self._can_cache(symbol, kind):
            self.save(
                cache_root=self.cache_root,
                snapshot_type=kind,
                target=symbol,
                profile=self.profile,
                snapshot=row,
            )
        self.emit_progress("completed", kind)
