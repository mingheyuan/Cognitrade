"""Clock, database timestamp and provider date conversions."""

from __future__ import annotations

import logging
from datetime import UTC, date, datetime, time
from typing import overload
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

_LOGGER = logging.getLogger(__name__)


def utc_now() -> datetime:
    return datetime.now(UTC)


def utc_now_iso() -> str:
    return utc_now().isoformat()


def as_aware_utc(value: datetime) -> datetime:
    """Treat an absent UTC offset as UTC, including tzinfo without an offset."""
    if value.tzinfo is None or value.utcoffset() is None:
        return value.replace(tzinfo=UTC)
    return value.astimezone(UTC)


def timestamp_utc(value: datetime) -> datetime:
    """Restore UTC on naive SQLite timestamps, respecting explicit tzinfo."""
    if value.tzinfo is None:
        return value.replace(tzinfo=UTC)
    return value.astimezone(UTC)


def optional_timestamp_utc(value: datetime | None) -> datetime | None:
    return None if value is None else timestamp_utc(value)


def to_iso(value: datetime | None) -> str | None:
    return None if value is None else as_aware_utc(value).isoformat()


@overload
def timestamp_iso(value: datetime) -> str: ...


@overload
def timestamp_iso(value: None) -> None: ...


def timestamp_iso(value: datetime | None) -> str | None:
    return None if value is None else timestamp_utc(value).isoformat()


def parse_date(value: object) -> date:
    """Require the entire input to be a date, excluding datetimes."""
    if isinstance(value, date) and not isinstance(value, datetime):
        return value
    return date.fromisoformat(str(value or ""))


def parse_report_date(value: object) -> date:
    """Keep date objects intact and accept the date prefix of report text."""
    if isinstance(value, date):
        return value
    return date.fromisoformat(str(value or "")[:10])


def parse_optional_date(value: object) -> date | None:
    if value is None or value == "":
        return None
    try:
        return date.fromisoformat(str(value)[:10])
    except ValueError:
        # An invalid optional report field cannot supply an event date.
        return None


def parse_date_object(value: object) -> date | None:
    """Read a local calendar day without interpreting a provider's date text."""
    match value:
        case datetime():
            return value.date()
        case date():
            return value
        case _:
            return None


def parse_calendar_date(value: object) -> date | None:
    """Use the local calendar day of a holdings disclosure."""
    day = parse_date_object(value)
    return day if day is not None else parse_optional_date(value)


def parse_iso_day_prefix(text: str) -> date | None:
    if not text:
        return None
    for candidate in (text, text[:10]):
        try:
            # Legacy feeds normalize every Z before falling back to the date prefix.
            normalized = candidate.replace("Z", "+00:00")
            return datetime.fromisoformat(normalized).date()
        except ValueError:
            # A provider can supply a bare date or a timestamp with a non-ISO suffix.
            try:
                day = date.fromisoformat(candidate)
            except ValueError:
                day = None
        if day is not None:
            return day
    return None


def parse_digit_date(value: object) -> date | None:
    """Read the first eight digits, including dates with Chinese separators."""
    digits = "".join(char for char in str(value or "") if char.isdigit())
    if len(digits) < 8:
        return None
    try:
        return date(int(digits[:4]), int(digits[4:6]), int(digits[6:8]))
    except ValueError:
        # Unparseable text in a research note supplies no date evidence.
        return None


def parse_compact_iso_date(value: str) -> str:
    return datetime.strptime(str(value), "%Y%m%d").strftime("%Y-%m-%d")


def parse_date_prefix(value: object) -> str:
    return str(value or "").replace("-", "")[:8]


def parse_numeric_date_key(value: object) -> str:
    """TuShare uses an empty sort key outside the eight-digit domain."""
    text = parse_date_prefix(value)
    return text if len(text) == 8 and text.isdigit() else ""


def parse_calendar_key(value: object) -> str:
    """Only real calendar days participate in the feed's lexical comparisons."""
    raw = parse_date_prefix(value)
    try:
        day = date.fromisoformat(f"{raw[:4]}-{raw[4:6]}-{raw[6:]}")
    except ValueError:
        # The empty sort key sorts before every valid day in the provider feed.
        return ""
    return day.strftime("%Y%m%d")


def parse_calendar_iso(value: object) -> str | None:
    key = parse_calendar_key(value)
    return f"{key[:4]}-{key[4:6]}-{key[6:]}" if key else None


def parse_market_date_text(value: object) -> str:
    """Format eight-character fields without validating or truncating labels."""
    text = str(value or "")
    return f"{text[:4]}-{text[4:6]}-{text[6:]}" if len(text) == 8 else text


def parse_date_prefix_iso(value: object) -> str:
    return parse_market_date_text(parse_date_prefix(value))


def cutoff_at_for_date(as_of_date: date, exchange_timezone: str) -> datetime:
    try:
        zone = ZoneInfo(exchange_timezone)
    except ZoneInfoNotFoundError as exc:
        raise ValueError(f"unknown exchange timezone: {exchange_timezone}") from exc
    local_cutoff = datetime.combine(as_of_date, time.max, tzinfo=zone)
    return local_cutoff.astimezone(UTC)


def parse_publication_time(value: object) -> datetime | None:
    if not value:
        return None
    text = str(value).strip().replace("/", "-")
    try:
        if len(text) == 10:
            # Date-only publication proves EOD visibility, not an intraday time.
            return datetime.combine(
                date.fromisoformat(text), time.max, ZoneInfo("Asia/Shanghai")
            ).astimezone(UTC)
        # Preserve the provider format, which uses Z only as a UTC suffix.
        normalized = text.replace("Z", "+00:00")
        parsed = datetime.fromisoformat(normalized)
        return (
            parsed.replace(tzinfo=ZoneInfo("Asia/Shanghai"))
            if parsed.tzinfo is None
            else parsed
        ).astimezone(UTC)
    except ValueError as exc:
        # An invalid provider stamp proves no publication time. Other tags may.
        _LOGGER.warning("publication time invalid type=%s", type(exc).__name__)
    return None
