from contextlib import nullcontext
from pathlib import Path
from unittest.mock import Mock, patch

import pytest
from sqlalchemy.orm import Session

from research_system.strategies.backtesting.market_data_gateway import MarketDataGateway
from research_system.strategies.backtesting.result_store import (
    ContentAddressedResultStore,
    canonical_json_bytes,
    json_content_hash,
)
from research_system.strategies.backtesting.service import StrategyBacktestService
from research_system.strategies.database import StrategyDatabase
from research_system.strategies.models import BacktestRun
from research_system.strategies.service import OwnerScope


def test_stored_bytes_and_hash_preserve_numeric_representation(tmp_path: Path) -> None:
    store = ContentAddressedResultStore(tmp_path)
    payload = {"z": 1, "a": "指数", "b": 1.0}
    obj = store.put_json(payload)
    assert Path(obj.uri).read_bytes() == '{"a":"指数","b":1.0,"z":1}'.encode()
    assert obj.size_bytes == len(canonical_json_bytes(payload))
    assert obj.content_hash == json_content_hash(payload)
    assert store.put_json(store.get_json(obj.uri)) == obj


@pytest.mark.parametrize(
    ("manifest", "expected"),
    [(None, "prior"), ({}, "prior"), ({"content_hash": "frozen"}, "frozen")],
)
def test_retry_prefers_result_manifest_without_mutating_original_request(
    tmp_path: Path, manifest: dict[str, str] | None, expected: str
) -> None:
    request = {
        "strategy_version_id": "v",
        "fund_code": "020464",
        "mode": "holdings_portfolio",
        "start_date": "2026-08-03",
        "end_date": "2026-08-04",
        "initial_cash": 10000,
        "market_data_manifest_hash": "prior",
    }
    store = ContentAddressedResultStore(tmp_path)
    result = store.put_json({"metrics": {}, "market_data_manifest": manifest})
    row = BacktestRun(
        id="r", status="completed", request_json=request, result_object_uri=result.uri
    )
    session = Mock(spec=Session)
    session.scalar.return_value = row
    database = Mock(spec=StrategyDatabase)
    database.session.return_value = nullcontext(session)
    service = StrategyBacktestService(
        database,
        market_data_gateway=MarketDataGateway(series_loader=lambda *_: []),
        object_store_root=tmp_path,
        recover=False,
    )
    try:
        with patch.object(service, "create", return_value={}) as create:
            service.retry(OwnerScope("t", "u", "actor"), "r")
        assert create.call_args.kwargs["market_data_manifest_hash"] == expected
        assert create.call_args.kwargs["parent_backtest_run_id"] == "r"
        assert request["market_data_manifest_hash"] == "prior"
    finally:
        service.close()
