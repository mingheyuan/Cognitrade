"""Trading dates for daily reports and settlement of late revisions."""
from __future__ import annotations

from datetime import UTC, date, datetime
from zoneinfo import ZoneInfo

from research_system.strategies.contracts import next_weekday, parse_strategy_document
from research_system.strategies.errors import StrategyDomainError
from research_system.strategies.models import StrategyAssignment, StrategyVersion
from research_system.strategies.trading_calendar import trading_dates


def report_trading_dates(start: date, end: date) -> list[date]:
    if end < start:
        raise StrategyDomainError("invalid_date_range", "结束日期不能早于开始日期")
    return trading_dates(start, end)


def parse_settlement_cutoff(assignment: StrategyAssignment, version: StrategyVersion, first_effective: date) -> datetime:
    defaults = parse_strategy_document(version.document_json).schedule_defaults
    overrides = assignment.schedule_json
    # Absent keys inherit the published version. Explicitly empty historical values
    # used the original exchange defaults, even for a version with a custom cutoff.
    timezone = ZoneInfo(str(overrides.get("timezone", defaults.timezone) or "Asia/Shanghai"))
    cutoff = overrides.get("settlement_cutoff", defaults.settlement_cutoff) or "08:30"
    hour, minute = str(cutoff).split(":", 1)
    return datetime(first_effective.year, first_effective.month, first_effective.day, int(hour), int(minute), tzinfo=timezone)


def report_effective_date(
    *,
    assignment: StrategyAssignment,
    version: StrategyVersion,
    as_of: date,
    revision: int,
    effective_date_policy: str = "live_cutoff",
    now: datetime | None = None,
) -> date:
    first_effective = next_weekday(as_of)
    if revision <= 1:
        return first_effective
    cutoff = parse_settlement_cutoff(assignment, version, first_effective)
    current = now if now is not None else datetime.now(UTC)
    if current.tzinfo is None:
        current = current.replace(tzinfo=cutoff.tzinfo)
    else:
        current = current.astimezone(cutoff.tzinfo)
    if effective_date_policy == "backfill_next_trading_day" and first_effective < current.date():
        return first_effective
    return next_weekday(first_effective) if current >= cutoff else first_effective
