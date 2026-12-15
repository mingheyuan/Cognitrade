from __future__ import annotations

from datetime import UTC, date, datetime

import pytest

from research_system.strategies.contracts import ScheduleDefaults, StrategyDocumentV1
from research_system.strategies.errors import StrategyDomainError
from research_system.strategies.models import StrategyAssignment, StrategyVersion
from research_system.strategies.reports.effective_date import (
    report_effective_date,
    report_trading_dates,
)


def published_version() -> StrategyVersion:
    document = StrategyDocumentV1(schedule_defaults=ScheduleDefaults(settlement_cutoff="09:15"))
    return StrategyVersion(document_json=document.model_dump(mode="json"))


@pytest.mark.parametrize(
    "revision,override,now,expected",
    [
        (1, {"settlement_cutoff": "08:00"}, datetime(2026, 8, 10, 12), date(2026, 8, 10)),
        (2, {}, datetime(2026, 8, 10, 9, 14), date(2026, 8, 10)),
        (2, {}, datetime(2026, 8, 10, 1, 15, tzinfo=UTC), date(2026, 8, 11)),
        (2, {"settlement_cutoff": "09:30"}, datetime(2026, 8, 10, 1, 15, tzinfo=UTC), date(2026, 8, 10)),
    ],
)
def test_friday_revision_settles_against_local_monday(
    revision: int, override: dict[str, str], now: datetime, expected: date,
) -> None:
    result = report_effective_date(
        assignment=StrategyAssignment(schedule_json=override), version=published_version(),
        as_of=date(2026, 8, 7), revision=revision, now=now,
    )
    assert result == expected


def test_backfill_uses_local_calendar_day_and_does_not_skip_same_day_cutoff() -> None:
    assignment = StrategyAssignment(schedule_json={})
    version = published_version()
    for hour, expected in [(15, date(2026, 8, 11)), (16, date(2026, 8, 10))]:
        assert report_effective_date(
            assignment=assignment, version=version, as_of=date(2026, 8, 7), revision=3,
            effective_date_policy="backfill_next_trading_day", now=datetime(2026, 8, 10, hour, tzinfo=UTC),
        ) == expected


def test_ordered_trading_sessions_and_reversed_range() -> None:
    friday, monday = date(2026, 8, 7), date(2026, 8, 10)
    assert report_trading_dates(friday, monday) == [friday, monday]
    with pytest.raises(StrategyDomainError) as caught:
        report_trading_dates(monday, friday)
    assert caught.value.code == "invalid_date_range"
