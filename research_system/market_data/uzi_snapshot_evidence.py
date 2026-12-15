"""Evidence from a native snapshot and the publication times of its links."""

from __future__ import annotations

import re
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta, timezone, tzinfo
from itertools import islice
from typing import Any
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from research_system.market_data.contracts import (
    EvidenceGrade,
    EvidenceInput,
    canonical_hash,
)

_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}")
_UTC_OFFSET_RE = re.compile(
    r"^(?:(?:UTC|GMT)\s*)?(?P<sign>[+-])(?P<hours>\d{1,2})(?::?(?P<minutes>\d{2}))?$",
    re.IGNORECASE,
)
_SOURCE_TIMEZONE_FIELDS = ("source_timezone", "timezone", "time_zone", "tz")
_QUALITATIVE_DIMENSIONS = frozenset(
    {
        "3_macro",
        "7_industry",
        "13_policy",
        "14_moat",
        "17_sentiment",
        "18_trap",
        "19_contests",
    }
)


def _url_records(value: object) -> Iterable[dict[str, object]]:
    if isinstance(value, Mapping):
        if any(value.get(key) for key in ("url", "pdf", "link")):
            yield dict(value)
        for child in value.values():
            yield from _url_records(child)
    elif isinstance(value, list):
        for child in value:
            yield from _url_records(child)


def _published_time(
    row: Mapping[str, object],
    *,
    fallback: datetime,
    source_timezone: str,
) -> tuple[datetime, bool, str, str | None]:
    invalid_fields: list[str] = []
    for key in ("published_at", "publish_time", "date", "公告日期", "报告日期"):
        value = row.get(key)
        if value is None:
            continue
        # A date-only Z suffix historically represents midnight in the source zone.
        text = str(value).strip().replace("Z", "+00:00")
        if not _DATE_RE.match(text):
            invalid_fields.append(key)
            continue
        try:
            parsed = datetime.fromisoformat(text)
        except ValueError:
            # Report invalid publication fields only if no later candidate resolves the time.
            invalid_fields.append(key)
            continue
        if parsed.tzinfo is None:
            local_timezone, timezone_error = _parse_timezone(source_timezone)
            if timezone_error:
                return fallback, False, "observed_at_fallback", timezone_error
            parsed = parsed.replace(tzinfo=local_timezone)
            basis = f"source_local:{source_timezone}"
        else:
            basis = "timestamp_offset"
        return parsed.astimezone(UTC), True, basis, None
    if invalid_fields:
        fields = ", ".join(dict.fromkeys(invalid_fields))
        return (
            fallback,
            False,
            "observed_at_fallback",
            f"has unparseable publication time field(s): {fields}",
        )
    return fallback, False, "observed_at_fallback", None


def _declared_timezone(value: Mapping[str, object]) -> str | None:
    for key in _SOURCE_TIMEZONE_FIELDS:
        timezone_value = value.get(key)
        if timezone_value is not None and str(timezone_value).strip():
            return str(timezone_value).strip()
    return None


def _parse_timezone(value: str) -> tuple[tzinfo, str | None]:
    name = value.strip()
    local_zone: tzinfo
    try:
        local_zone = ZoneInfo(name)
    except (ValueError, ZoneInfoNotFoundError):
        match = _UTC_OFFSET_RE.match(name)
        if match is None:
            return UTC, f"has invalid source timezone: {name or '<empty>'}"
        hours = int(match.group("hours"))
        minutes = int(match.group("minutes") or 0)
        if hours > 23 or minutes > 59:
            return UTC, f"has invalid source timezone: {name}"
        direction = 1 if match.group("sign") == "+" else -1
        local_zone = timezone(direction * timedelta(hours=hours, minutes=minutes))
    return local_zone, None


def _looks_official(address: str) -> bool:
    # This classification is an existing audit rule over the whole address.
    url = address.lower()
    return any(
        token in url for token in ("cninfo.com.cn", "sse.com.cn", "szse.cn", "gov.cn")
    )


@dataclass(frozen=True)
class SnapshotEvidence:
    dimension: str
    provider_id: str
    source: Mapping[str, Any]
    observed_at: datetime
    source_timezone: str
    pit_safe: bool

    @classmethod
    def from_provider(
        cls,
        source: object,
        *,
        dimension: str,
        observed_at: datetime,
        exchange_timezone: str,
        pit_safe: bool,
    ) -> SnapshotEvidence:
        metadata = source if isinstance(source, Mapping) else {}
        provider = str(
            metadata.get("provider_id")
            or metadata.get("source_id")
            or f"uzi:{dimension}"
        )
        return cls(
            dimension,
            provider,
            metadata,
            observed_at,
            _declared_timezone(metadata) or exchange_timezone,
            pit_safe,
        )

    def project(
        self,
        raw: Mapping[str, object],
        *,
        cutoff_at: datetime,
        reconstruction: Mapping[str, object] | None,
    ) -> tuple[list[EvidenceInput], list[str]]:
        if reconstruction is not None:
            # A dated provider response covers its structured facts. Links remain
            # in raw until a separate archive can establish their document versions.
            return [self._historical_record(raw, reconstruction, cutoff_at)], []

        evidence: list[EvidenceInput] = []
        errors: list[str] = []
        if self.pit_safe and self.dimension not in _QUALITATIVE_DIMENSIONS:
            evidence.append(
                EvidenceInput(
                    provider=self.provider_id,
                    source_kind="structured",
                    content_hash=canonical_hash(
                        {"provider": self.provider_id, "raw": raw}
                    ),
                    published_at=self.observed_at,
                    observed_at=self.observed_at,
                    grade=EvidenceGrade.A,
                    immutable_proof=True,
                    metadata={
                        "dimension": self.dimension,
                        "native_source": dict(self.source),
                    },
                )
            )

        for index, row in enumerate(islice(_url_records(raw), 20)):
            link = self._link_evidence(row, index)
            if isinstance(link, str):
                errors.append(link)
            else:
                evidence.append(link)
        if not evidence:
            evidence.append(self._unverified_record(raw))
        return evidence, errors

    def _historical_record(
        self,
        raw: Mapping[str, object],
        reconstruction: Mapping[str, object],
        cutoff_at: datetime,
    ) -> EvidenceInput:
        return EvidenceInput(
            provider=self.provider_id,
            source_kind="historical_structured",
            content_hash=canonical_hash(
                {
                    "provider": self.provider_id,
                    "raw": raw,
                    "reconstruction": reconstruction,
                }
            ),
            published_at=cutoff_at,
            observed_at=self.observed_at,
            grade=EvidenceGrade.B,
            immutable_proof=True,
            metadata={"dimension": self.dimension, "reconstruction": reconstruction},
        )

    def _unverified_record(self, raw: Mapping[str, object]) -> EvidenceInput:
        return EvidenceInput(
            provider=self.provider_id,
            source_kind="search"
            if self.dimension in _QUALITATIVE_DIMENSIONS
            else "structured",
            content_hash=canonical_hash({"provider": self.provider_id, "raw": raw}),
            published_at=self.observed_at,
            observed_at=self.observed_at,
            grade=EvidenceGrade.C,
            immutable_proof=False,
            metadata={
                "dimension": self.dimension,
                "reason": "PIT evidence is not independently verifiable",
            },
        )

    def _link_evidence(
        self, row: Mapping[str, object], index: int
    ) -> EvidenceInput | str:
        published, timestamp_present, basis, error = _published_time(
            row,
            fallback=self.observed_at,
            source_timezone=_declared_timezone(row) or self.source_timezone,
        )
        if error:
            return f"evidence row {index} {error}"
        if published > self.observed_at:
            return (
                f"evidence row {index} published_at {published.isoformat()} is after "
                f"observed_at {self.observed_at.isoformat()}"
            )
        url = str(row.get("url") or row.get("pdf") or row.get("link"))
        official = _looks_official(url)
        verified = self.pit_safe and official and timestamp_present
        return EvidenceInput(
            provider=str(row.get("provider") or row.get("source") or self.provider_id),
            source_url=url,
            source_kind="official_disclosure" if official else "web",
            title=str(row.get("title") or row.get("name") or "")[:512] or None,
            content_hash=canonical_hash({"row": row, "index": index}),
            published_at=published,
            observed_at=self.observed_at,
            grade=EvidenceGrade.A if verified else EvidenceGrade.C,
            immutable_proof=False,
            metadata={"dimension": self.dimension, "published_at_basis": basis},
        )
