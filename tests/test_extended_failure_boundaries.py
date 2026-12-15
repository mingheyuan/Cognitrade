"""Failure isolation and data retention under injected I/O faults."""

from __future__ import annotations

import sqlite3
from contextlib import closing
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

import pytest

from domain_packs.finance_ashare.tools import security_master
from research_system.adapters.storage.qdrant_adapter import (
    QdrantAdapter,
    QdrantUnavailableError,
)
from research_system.api.paper_trading_service import (
    PaperTradingError,
    PaperTradingService,
)
from research_system.market_data.research_archive import ResearchDocumentStore
from research_system.runtime.core.core_loop import CoreLoopExecutor
from research_system.runtime.intake.request_intake import RequestIntakeService
from research_system.runtime.platform.settings import Settings
from research_system.runtime.storage.jsonl import write_json
from research_system.schemas.protocol import RequestEnvelope
from research_system.strategies.backtesting.service import StrategyBacktestService


@pytest.mark.parametrize("failure", [TimeoutError("private URL"), RuntimeError("locked")])
def test_failed_collection_lookup_never_deletes_an_index(
    failure: Exception, caplog: pytest.LogCaptureFixture
) -> None:
    settings = Mock(spec=Settings)
    settings.qdrant_url = None
    settings.qdrant_collection_name = "documents"
    settings.embedding_dimensions = 8
    settings.qdrant_hybrid_candidate_limit = 30
    settings.qdrant_vector_weight = 0.5
    settings.qdrant_lexical_weight = 0.5
    client = Mock()
    client.get_collections.return_value.collections = [SimpleNamespace(name="documents")]
    client.get_collection.side_effect = failure
    with (
        patch.object(QdrantAdapter, "_build_client", return_value=client),
        pytest.raises(QdrantUnavailableError, match="metadata"),
    ):
        QdrantAdapter(settings)
    client.get_collection.assert_called_once_with("documents")
    client.delete_collection.assert_not_called()
    client.create_collection.assert_not_called()
    assert "search.collection_metadata failed" in caplog.text
    assert "private URL" not in caplog.text


def test_sql_transaction_rolls_back_on_caller_failure(tmp_path: Path) -> None:
    paper = PaperTradingService(
        database_path=tmp_path / "paper.db", market_data=Mock(), trading_calendar=Mock(), matcher=Mock(),
    )
    with paper._connection() as connection:
        connection.execute("create table sample (value integer unique)")
    with pytest.raises(sqlite3.IntegrityError), paper._connection() as connection:
        connection.executemany("insert into sample values (?)", [(42,), (42,)])
    with paper._connection() as connection:
        assert connection.execute("select count(*) from sample").fetchone()[0] == 0


def test_invalid_quote_keeps_the_number_error_code() -> None:
    with pytest.raises(PaperTradingError, match="格式无效") as error:
        PaperTradingService._decimal("broken")
    assert error.value.code == "invalid_number"


def test_failed_copy_preserves_both_filesystem_errors(tmp_path: Path) -> None:
    target = tmp_path / "target"
    target.mkdir()
    with (
        patch.object(Path, "replace", side_effect=PermissionError("rename denied")),
        patch("research_system.runtime.storage.jsonl.time.sleep"),
        pytest.raises(PermissionError, match="rename denied") as error,
    ):
        write_json(target, {"status": "running"})
    assert isinstance(error.value.__cause__, IsADirectoryError)


def test_invalid_checkpoint_is_diagnosed(tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
    write_json(tmp_path / "core_tool_results.json", [{"unexpected": "private tool payload"}])
    assert CoreLoopExecutor._load_tool_results(tmp_path) == []
    assert "core.tool_checkpoint failed type=ValidationError count=" in caplog.text
    assert "private tool payload" not in caplog.text


def test_index_corruption_is_visible_and_cannot_prove_reuse(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    store = ResearchDocumentStore(tmp_path)
    url = "https://example.invalid/document"
    index = store._url_index_path(url)
    index.parent.mkdir(parents=True)
    index.write_text("{", encoding="utf-8")
    assert store.lookup_immutable_url(url) is None
    assert "archive.url_index failed type=JSONDecodeError count=" in caplog.text


def test_catalogue_failure_still_uses_the_next_configured_source(
    caplog: pytest.LogCaptureFixture,
) -> None:
    frame = Mock(empty=False)
    frame.to_dict.return_value = [{"代码": "600519", "名称": "样例"}]
    with patch.object(security_master, "call_with_retry", side_effect=[TimeoutError(), frame]) as loader:
        rows = security_master.AShareSecurityMaster().rows()
    assert rows[0]["symbol"] == "600519"
    assert loader.call_count == 2
    assert "securities.catalog failed type=TimeoutError count=" in caplog.text


def test_classifier_failure_does_not_hide_registry_failure(caplog: pytest.LogCaptureFixture) -> None:
    provider = Mock(available=True)
    provider.parse.side_effect = TimeoutError("private prompt")
    packs = Mock()
    packs.list.return_value = []
    intake = RequestIntakeService(packs, llm_provider=provider)
    request = RequestEnvelope(user_query="example")
    assert intake._classify_with_model(request, runtime_context=None) is None
    assert "intake.classify failed type=TimeoutError count=" in caplog.text
    assert "private prompt" not in caplog.text
    packs.list.side_effect = RuntimeError("manifest failed")
    with pytest.raises(RuntimeError, match="manifest failed"):
        intake._classify_with_model(request, runtime_context=None)
    provider.parse.assert_called_once()


def test_backtest_heartbeat_reports_each_failed_tick(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    database = Mock()
    database.session.side_effect = OSError("database unavailable")
    stop = Mock()
    stop.wait.side_effect = [False, False, True]
    with closing(StrategyBacktestService(
        database, market_data_gateway=Mock(), object_store_root=tmp_path, signal_core=Mock(),
    )) as backtest:
        backtest._heartbeat_loop("sample", stop)
    assert "backtest.recovery failed type=OSError count=" in caplog.text
    assert caplog.text.count("backtest.heartbeat failed type=OSError count=") == 2
    assert stop.wait.call_count == 3
