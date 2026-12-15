"""Scope draft recovery to the requested job and its selected tasks."""

from collections.abc import Iterator
from datetime import date
from unittest.mock import create_autospec

import pytest
from sqlalchemy.orm import Session

from research_system.market_data.agent_recovery import (
    DraftAgentRecoveryError,
    load_coverage_snapshots,
    select_draft_tasks,
)
from research_system.market_data.contracts import DimensionCoverage
from research_system.market_data.models import (
    MarketDataCollectionJob,
    MarketDataCollectionTask,
    MarketDataSnapshot,
)
from research_system.strategies.database import StrategyDatabase


@pytest.fixture
def jobs() -> Iterator[Session]:
    database = StrategyDatabase("sqlite://")
    day = date(2026, 8, 10)
    try:
        database.create_schema()
        with database.session() as session:
            for key in ("current", "other"):
                session.add(
                    MarketDataCollectionJob(
                        id=key,
                        tenant_id="tenant",
                        user_id="reader",
                        requested_by="reader",
                        idempotency_key=key,
                        start_date=day,
                        end_date=day,
                    )
                )
                session.flush()
                for dimension in ("0_basic", "2_kline"):
                    session.add(
                        MarketDataCollectionTask(
                            id=f"{key}-{dimension}",
                            job_id=key,
                            symbol="600519.SH",
                            market="CN",
                            exchange_timezone="Asia/Shanghai",
                            dimension=dimension,
                            start_date=day,
                            end_date=day,
                        )
                    )
            session.flush()
            yield session
    finally:
        database.close()


def test_no_filter_and_empty_scope_differ(jobs: Session) -> None:
    assert {t.dimension for t in select_draft_tasks(jobs, "current", None)} == {
        "0_basic",
        "2_kline",
    }
    assert select_draft_tasks(jobs, "current", []) == []


def test_scoped_tasks_consume_an_iterator_once(jobs: Session) -> None:
    requested = iter(["current-2_kline", "current-2_kline"])
    assert [t.dimension for t in select_draft_tasks(jobs, "current", requested)] == [
        "2_kline"
    ]


def test_missing_job_precedes_scope_errors(jobs: Session) -> None:
    with pytest.raises(DraftAgentRecoveryError) as exc:
        select_draft_tasks(jobs, "missing", ["current-0_basic"])
    assert exc.value.code == "collection_job_not_found"


def test_scope_may_not_include_another_job(jobs: Session) -> None:
    with pytest.raises(DraftAgentRecoveryError) as exc:
        select_draft_tasks(jobs, "current", ["current-0_basic", "other-2_kline"])
    assert exc.value.code == "postfetch_task_scope_invalid"


def test_a_single_string_is_not_a_sequence_of_task_ids(jobs: Session) -> None:
    with pytest.raises(DraftAgentRecoveryError, match="补搜任务范围无效"):
        select_draft_tasks(jobs, "current", "current-0_basic")


def test_only_identified_snapshots_are_loaded() -> None:
    session = create_autospec(Session, instance=True)
    row = MarketDataSnapshot(id="linked", dimension="0_basic")
    session.get.return_value = row
    dimensions = [
        DimensionCoverage(
            dimension="0_basic", ordinal=0, label="基本", snapshot_id="linked"
        ),
        DimensionCoverage(dimension="2_kline", ordinal=2, label="日线"),
    ]
    assert load_coverage_snapshots(session, dimensions) == {"0_basic": row}
    session.get.assert_called_once_with(MarketDataSnapshot, "linked")
