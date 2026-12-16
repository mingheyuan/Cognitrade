from __future__ import annotations

from collections.abc import Iterator
from pathlib import Path

import pytest
from sqlalchemy import select

from research_system.strategies.contracts import BacktestMode, StrategyDocumentV1
from research_system.strategies.database import StrategyDatabase
from research_system.strategies.errors import (
    StrategyConflict,
    StrategyDomainError,
    StrategyNotFound,
)
from research_system.strategies.models import StrategyVersion
from research_system.strategies.service import OwnerScope, StrategyService

_OWNER = OwnerScope("tenant", "user", "actor")


@pytest.fixture
def service(tmp_path: Path) -> Iterator[StrategyService]:
    instance = StrategyService(
        StrategyDatabase("sqlite:///:memory:"), workspace_root=tmp_path
    )
    try:
        yield instance
    finally:
        instance.close()


def test_catalog_keeps_partial_version_fields_and_original_document(
    service: StrategyService,
) -> None:
    strategy = service.create_strategy(_OWNER, name="示例")
    strategy_id = str(strategy["id"])
    raw = {
        "report_inputs": {"research_profile": "lite"},
        "pins": {"model_id": "archive"},
    }
    with service.database.session() as session:
        session.add(
            StrategyVersion(
                id="historical",
                strategy_id=strategy_id,
                version_number=1,
                content_hash="a" * 64,
                document_json=raw,
                published_by="actor",
            )
        )
    detail = service.get_version(_OWNER, strategy_id, "historical")
    assert detail["research_profile"] == "lite"
    assert detail["schema_version"] == "1"
    assert detail["signal_model"] == "legacy_fund_composite"
    assert detail["document"] == raw
    with pytest.raises(StrategyNotFound):
        service.get_version(
            OwnerScope("tenant", "other", "actor"), strategy_id, "historical"
        )


def test_create_and_update_reject_the_same_forbidden_schedule(
    service: StrategyService,
) -> None:
    strategy = service.create_strategy(
        _OWNER, name="示例", document=StrategyDocumentV1().model_dump(mode="json")
    )
    strategy_id = str(strategy["id"])
    service.publish(_OWNER, strategy_id)
    invalid = {"buy": 88}
    with pytest.raises(StrategyDomainError) as creation:
        service.create_assignment(
            _OWNER,
            strategy_id=strategy_id,
            fund_code="110011",
            fund_name=None,
            mode=BacktestMode.FUND_ONLY,
            schedule=invalid,
        )
    binding = service.create_assignment(
        _OWNER,
        strategy_id=strategy_id,
        fund_code="110011",
        fund_name=None,
        mode=BacktestMode.FUND_ONLY,
        schedule={"enabled": True},
    )
    with pytest.raises(StrategyDomainError) as change:
        service.update_assignment(
            _OWNER, str(binding["id"]), enabled=False, schedule=invalid
        )
    assert creation.value.code == change.value.code == "assignment_override_forbidden"
    updated = service.update_assignment(
        _OWNER, str(binding["id"]), schedule={"local_time": "18:30"}
    )
    assert updated["enabled"] is True
    assert updated["schedule"] == {
        **StrategyDocumentV1().schedule_defaults.model_dump(mode="json"),
        "enabled": True,
        "local_time": "18:30",
    }


@pytest.mark.parametrize(
    ("account", "fund", "reason"),
    [
        (" ", "", "invalid_paper_account"),
        ("a" * 129, "code", "invalid_paper_account"),
        ("account", "  ", "invalid_fund_code"),
        ("account", "f" * 33, "invalid_fund_code"),
    ],
)
def test_promotion_validates_identifiers_before_lookup(
    service: StrategyService, account: str, fund: str, reason: str
) -> None:
    with pytest.raises(StrategyDomainError) as error:
        service.promote(
            _OWNER,
            strategy_id="missing",
            version_id="missing",
            account_id=account,
            fund_code=fund,
            mode=BacktestMode.FUND_ONLY,
        )
    assert error.value.code == reason


def test_promotion_checks_matching_assignment_before_verification(
    service: StrategyService,
) -> None:
    strategy = service.create_strategy(
        _OWNER, name="示例", document=StrategyDocumentV1().model_dump(mode="json")
    )
    strategy_id = str(strategy["id"])
    version = service.publish(_OWNER, strategy_id)

    def promote() -> None:
        service.promote(
            _OWNER,
            strategy_id=strategy_id,
            version_id=str(version["id"]),
            account_id=" account ",
            fund_code=" 110011 ",
            mode=BacktestMode.FUND_ONLY,
        )

    with pytest.raises(StrategyConflict) as no_assignment:
        promote()
    assert no_assignment.value.code == "strategy_assignment_missing"
    service.create_assignment(
        _OWNER,
        strategy_id=strategy_id,
        fund_code="110011",
        fund_name=None,
        mode=BacktestMode.FUND_ONLY,
    )
    with pytest.raises(StrategyConflict) as no_confirmation:
        promote()
    assert no_confirmation.value.code == "strategy_version_not_verified"
    assert service.list_paper_bindings(_OWNER) == {"bindings": []}
    with service.database.session() as session:
        state = session.scalar(
            select(StrategyVersion.governance_state).where(
                StrategyVersion.strategy_id == strategy_id
            )
        )
    assert state == "published"
