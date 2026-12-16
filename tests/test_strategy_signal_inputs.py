from __future__ import annotations

from collections.abc import Iterator
from datetime import date

import pytest
from sqlalchemy import func, select

from research_system.strategies.contracts import (
    StrategyDocumentV1,
    StrategyDocumentV2,
    strategy_content_hash,
)
from research_system.strategies.database import StrategyDatabase
from research_system.strategies.errors import StrategyConflict
from research_system.strategies.models import (
    DailyReportNode,
    DailyReportSet,
    FactorSnapshot,
    Strategy,
    StrategyAssignment,
    StrategyVersion,
    TradeSignal,
)
from research_system.strategies.service import OwnerScope
from research_system.strategies.signals import SignalEngineService

_OWNER = OwnerScope("tenant", "user", "analyst")
_OWNER_FIELDS = {"tenant_id": _OWNER.tenant_id, "user_id": _OWNER.user_id}
_DAY = date(2026, 8, 3)
_EFFECTIVE = date(2026, 8, 4)


@pytest.fixture
def database() -> Iterator[StrategyDatabase]:
    db = StrategyDatabase("sqlite:///:memory:")
    db.create_schema()
    try:
        with db.session() as session:
            session.add(
                Strategy(id="s", name="test", lifecycle="published", **_OWNER_FIELDS)
            )
            session.flush()
            versions: tuple[StrategyDocumentV1 | StrategyDocumentV2, ...] = (
                StrategyDocumentV1(),
                StrategyDocumentV2(),
            )
            for number, doc in enumerate(versions, 1):
                session.add(
                    StrategyVersion(
                        id=f"v{number}",
                        version_number=number,
                        strategy_id="s",
                        published_by="user",
                        document_json=doc.model_dump(mode="json"),
                        content_hash=strategy_content_hash(doc),
                    )
                )
            session.flush()
            session.add(
                StrategyAssignment(
                    id="a",
                    strategy_id="s",
                    fund_code="110011",
                    mode="holdings_portfolio",
                    active_version_id="v1",
                    pending_version_id="v2",
                    effective_from=_EFFECTIVE,
                    **_OWNER_FIELDS,
                )
            )
            session.flush()
            session.add(
                DailyReportSet(
                    id="r",
                    assignment_id="a",
                    fund_code="110011",
                    as_of_date=_DAY,
                    effective_date=_EFFECTIVE,
                    pin_set_hash="a" * 64,
                    revision=1,
                    status="final",
                    max_top_n=1,
                    coverage=1,
                    source_hash="b" * 64,
                    **_OWNER_FIELDS,
                )
            )
            session.flush()
            session.add(
                DailyReportNode(
                    id="stock",
                    report_set_id="r",
                    node_type="holding_uzi",
                    subject_code="600000",
                    rank=1,
                    canonical_key="stock:600000",
                    status="completed",
                    confidence=1.0,
                    disclosed_weight_pct=8.0,
                    effective_weight_pct=8.0,
                    source_json={"uzi_overall_score": 88.0, "report_allowed": True},
                    **_OWNER_FIELDS,
                )
            )
        yield db
    finally:
        db.close()


def test_preview_is_read_only_on_the_activation_date(
    database: StrategyDatabase,
) -> None:
    result = SignalEngineService(database).preview(
        _OWNER, assignment_id="a", report_set_id="r"
    )
    assert result["persisted"] is False
    assert result["strategy_version_id"] == "v1"
    with database.session() as session:
        assignment = session.get(StrategyAssignment, "a")
        assert assignment is not None
        assert (assignment.active_version_id, assignment.pending_version_id) == (
            "v1",
            "v2",
        )
        assert session.scalar(select(func.count()).select_from(FactorSnapshot)) == 0
        assert session.scalar(select(func.count()).select_from(TradeSignal)) == 0


def test_explicit_version_does_not_activate_pending_or_duplicate_records(
    database: StrategyDatabase,
) -> None:
    engine = SignalEngineService(database)
    for _ in range(2):
        result = engine.recompute(
            _OWNER, assignment_id="a", report_set_id="r", strategy_version_id="v1"
        )
        assert result["strategy_version_id"] == "v1"
    with database.session() as session:
        assignment = session.get(StrategyAssignment, "a")
        assert assignment is not None and assignment.pending_version_id == "v2"
        signals = session.scalars(select(TradeSignal).order_by(TradeSignal.kind)).all()
        assert [row.kind for row in signals] == ["fund", "holding_stock"]
        assert all(row.expires_after == date(2026, 8, 7) for row in signals)
        assert "fund_report_missing" in signals[0].reasons_json
        assert (
            signals[0].factor_snapshot_id
            == session.scalars(select(FactorSnapshot.id)).one()
        )
        assert signals[1].factor_snapshot_id is None


def test_automatic_activation_writes_only_the_original_report_plan(
    database: StrategyDatabase,
) -> None:
    engine = SignalEngineService(database)
    for _ in range(2):
        result = engine.recompute(_OWNER, assignment_id="a", report_set_id="r")
        assert result["strategy_version_id"] == "v2"
        assert result["signal_model"] == "report_conditions_v1"
        assert result["fund_signal"] is result["factor_snapshot"] is None
    with database.session() as session:
        assignment = session.get(StrategyAssignment, "a")
        assert assignment is not None
        assert (assignment.active_version_id, assignment.pending_version_id) == (
            "v2",
            None,
        )
        assert session.scalar(select(func.count()).select_from(FactorSnapshot)) == 0
        signal = session.scalars(select(TradeSignal)).one()
        assert signal.kind == "holding_stock"
        assert signal.expires_after == date(2026, 8, 6)
        assert signal.execution_plan_json is not None
        assert signal.execution_plan_json["source_node_id"] == "stock"
    with pytest.raises(StrategyConflict) as error:
        engine.carry_forward(_OWNER, assignment_id="a", as_of_date=_EFFECTIVE)
    assert error.value.code == "report_conditions_immutable_validity"


def test_unsettled_report_cannot_activate_pending_version(
    database: StrategyDatabase,
) -> None:
    with database.session() as session:
        report = session.get(DailyReportSet, "r")
        assert report is not None
        report.status = "building"
    with pytest.raises(StrategyConflict) as error:
        SignalEngineService(database).recompute(
            _OWNER, assignment_id="a", report_set_id="r"
        )
    assert error.value.code == "daily_report_not_final"
    with database.session() as session:
        assignment = session.get(StrategyAssignment, "a")
        assert assignment is not None and assignment.pending_version_id == "v2"
        assert session.scalar(select(func.count()).select_from(TradeSignal)) == 0
