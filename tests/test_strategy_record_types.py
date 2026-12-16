from collections.abc import Iterator

import pytest

from research_system.strategies.database import StrategyDatabase
from research_system.strategies.errors import (
    StrategyConflict,
    StrategyDomainError,
    StrategyNotFound,
)
from research_system.strategies.models import Strategy
from research_system.strategies.repository import StrategyRepository


@pytest.fixture
def database() -> Iterator[StrategyDatabase]:
    db = StrategyDatabase("sqlite:///:memory:")
    db.create_schema()
    try:
        with db.session() as session:
            session.add_all(
                [
                    Strategy(id="mine", name="mine", tenant_id="t", user_id="u"),
                    Strategy(
                        id="other-user", name="other user", tenant_id="t", user_id="v"
                    ),
                    Strategy(
                        id="other-tenant",
                        name="other tenant",
                        tenant_id="s",
                        user_id="u",
                    ),
                    Strategy(
                        id="system",
                        name="system",
                        tenant_id="s",
                        user_id="v",
                        is_system_template=True,
                    ),
                ]
            )
        yield db
    finally:
        db.close()


def test_owner_predicate_checks_both_keys_and_system_access_is_explicit(
    database: StrategyDatabase,
) -> None:
    repo = StrategyRepository()
    with database.session() as session:
        rows = repo.list_strategies(session, tenant_id="t", user_id="u")
        assert [row.id for row in rows] == ["system", "mine"]
        assert (
            repo.get_strategy(
                session, "system", tenant_id="t", user_id="u", allow_system=False
            )
            is None
        )
        for key in ("other-user", "other-tenant"):
            assert repo.get_strategy(session, key, tenant_id="t", user_id="u") is None


def test_event_payloads_are_copied_and_history_is_owner_scoped(
    database: StrategyDatabase,
) -> None:
    repo = StrategyRepository()
    body: dict[str, object] = {"key": None, "flags": [False, 0]}
    with database.session() as session:
        repo.append_event(
            session,
            tenant_id="t",
            user_id="u",
            strategy_id="mine",
            actor_id="a",
            event_type="note",
            payload=body,
        )
        body["key"] = "later"
        empty = repo.append_event(
            session,
            tenant_id="t",
            user_id="u",
            strategy_id=None,
            actor_id="a",
            event_type="start",
        )
        assert empty.payload_json == {}
    with database.session() as session:
        records = repo.list_events(
            session, tenant_id="t", user_id="u", strategy_id="mine"
        )
        assert [row.payload_json for row in records] == [
            {"key": None, "flags": [False, 0]}
        ]
        assert (
            repo.list_events(session, tenant_id="s", user_id="u", strategy_id="mine")
            == []
        )
        assert (
            repo.list_events(session, tenant_id="t", user_id="v", strategy_id="mine")
            == []
        )


def test_conflict_details_keep_null_and_false_independent_of_later_mutations() -> None:
    data: dict[str, object] = {"missing": None, "completed": False}
    error = StrategyConflict("pending", "未完成", details=data)
    data.clear()
    assert error.details == {"missing": None, "completed": False}
    assert (error.code, str(error), error.status_code) == ("pending", "未完成", 409)
    empty = StrategyDomainError("empty", "空")
    empty.details["field"] = "x"
    missing = StrategyNotFound()
    assert missing.details == {}
    assert missing.status_code == 404
