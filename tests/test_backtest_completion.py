from contextlib import nullcontext
from datetime import date
from pathlib import Path
from unittest.mock import Mock, patch

import pytest
from sqlalchemy.orm import Session

from research_system.strategies.backtesting.market_data_gateway import MarketDataGateway
from research_system.strategies.backtesting.result_store import json_content_hash
from research_system.strategies.backtesting.service import StrategyBacktestService
from research_system.strategies.database import StrategyDatabase
from research_system.strategies.models import BacktestRun
from research_system.strategies.service import OwnerScope


@pytest.mark.parametrize("cancel", [False, True])
def test_worker_checks_cancel_after_saving_before_retaining_replay_objects(
    tmp_path: Path, cancel: bool
) -> None:
    row = BacktestRun(
        id="job", status="running", lease_owner="worker", cancel_requested=cancel
    )
    session = Mock(spec=Session)
    session.get.return_value = row
    database = Mock(spec=StrategyDatabase)
    database.session.return_value = nullcontext(session)
    service = StrategyBacktestService(
        database,
        market_data_gateway=MarketDataGateway(series_loader=lambda *_: []),
        object_store_root=tmp_path,
        recover=False,
    )
    manifest = service.result_store.put_json(
        {"purpose": "report_condition_backtest_prices"}
    )
    result = {
        "metrics": {"trade_count": 1},
        "market_data_manifest": {
            "content_hash": manifest.content_hash,
            "uri": manifest.uri,
            "size_bytes": manifest.size_bytes,
        },
    }
    links = [
        {"signal_id": "s1", "trading_date": date(2026, 8, 3), "usage_reason": "entry"}
    ]
    scope = OwnerScope("t", "u", "worker")
    try:
        with (
            patch("research_system.strategies.backtesting.service.Thread") as heartbeat,
            patch.object(service, "_claim", return_value=(scope, {})),
            patch.object(service, "_check_control") as control,
            patch.object(service, "_run", return_value=(result, "input", links)),
            patch.object(service, "_retain_result_object") as retain,
        ):
            service._execute("job")
        assert row.lease_owner is None
        assert row.completed_at is not None
        assert control.call_count == 3
        heartbeat.return_value.join.assert_called_once_with(timeout=1.0)
        if cancel:
            assert row.status == "cancelled"
            retain.assert_not_called()
            session.add.assert_not_called()
        else:
            assert row.status == "completed"
            assert row.input_snapshot_hash == "input"
            assert row.metrics_json == {"trade_count": 1}
            assert row.result_content_hash == json_content_hash(result)
            assert [call.kwargs["content_hash"] for call in retain.call_args_list] == [
                json_content_hash(result),
                manifest.content_hash,
            ]
            assert session.add.call_args.args[0].signal_id == "s1"
    finally:
        service.close()
