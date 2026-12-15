"""Collection and database error boundaries exercised without a live provider."""

from __future__ import annotations

from contextlib import closing
from pathlib import Path
from time import monotonic
from types import SimpleNamespace
from unittest.mock import Mock, patch

import pytest
from sqlalchemy import text

from research_system.market_data.ingestion import observe_snapshot
from research_system.market_data.kline_price_evidence import (
    BaoStockPriceEvidenceCollector,
)
from research_system.market_data.recovery import MarketDataRecoveryScheduler
from research_system.market_data.research_archive_text import (
    ResearchTextError,
    extract_pdf_text,
)
from research_system.strategies.database import StrategyDatabase


def test_recovery_scans_independent_queues(caplog: pytest.LogCaptureFixture) -> None:
    stocks, funds = Mock(), Mock()
    stocks.resume_pending.side_effect = OSError("private connection")
    funds.resume_pending.return_value = ["batch"]
    scheduler = MarketDataRecoveryScheduler(stocks, funds, resume_subscription_jobs=True)
    assert scheduler.tick() == {"equity": [], "fund": ["batch"]}
    funds.resume_pending.assert_called_once_with(resume_subscription_jobs=True)
    assert "market.recover_equity failed type=OSError count=" in caplog.text
    assert "private connection" not in caplog.text


def test_telemetry_failure_does_not_mutate_snapshot(caplog: pytest.LogCaptureFixture) -> None:
    registry = Mock()
    registry.get.side_effect = KeyError("legacy dimension")
    snapshot = SimpleNamespace(dimension="legacy")
    with patch("research_system.market_data.ingestion.telemetry_enabled", return_value=True):
        observe_snapshot(snapshot, registry=registry)
    assert snapshot.dimension == "legacy"
    assert "snapshots.observe failed type=KeyError count=" in caplog.text


def test_pdf_failure_uses_a_static_error_and_redacts_the_document(caplog: pytest.LogCaptureFixture) -> None:
    page = Mock()
    page.extract_text.side_effect = RuntimeError("private document text")
    with pytest.raises(ResearchTextError) as caught:
        extract_pdf_text(SimpleNamespace(pages=[page]))
    assert caught.value.code == "archive_text_extraction_failed"
    assert "archive.extract_pdf failed type=RuntimeError count=" in caplog.text
    assert "private document text" not in caplog.text


def test_pdf_deadline_keeps_its_domain_reason() -> None:
    page = Mock()
    with pytest.raises(ResearchTextError) as caught:
        extract_pdf_text(SimpleNamespace(pages=[page]), deadline=monotonic() - 1)
    assert caught.value.code == "archive_cancelled_or_deadline"
    page.extract_text.assert_not_called()


def test_failed_dividend_stream_cannot_confirm_a_zero_result(caplog: pytest.LogCaptureFixture) -> None:
    rows, evidence = BaoStockPriceEvidenceCollector._query(
        Mock(side_effect=TimeoutError("offline")),
        "dividends", {"year": "2026"}, deadline=monotonic() + 60, normalizer=Mock(),
    )
    assert rows == []
    assert evidence == {
        "source": "dividends", "status": "timeout", "result_count": None,
        "parameters": {"year": "2026"}, "error_reason": "TimeoutError",
    }
    assert "prices.query failed type=TimeoutError count=" in caplog.text


@pytest.mark.parametrize("memory", [True, False])
def test_failed_nested_write_keeps_the_outer_transaction(tmp_path: Path, memory: bool) -> None:
    url = "sqlite:///:memory:" if memory else f"sqlite:///{tmp_path / 'example.db'}"
    with closing(StrategyDatabase(url)) as database:
        with database.session() as session:
            session.execute(text("CREATE TABLE samples (value INTEGER)"))
        with database.write_session() as outer:
            outer.execute(text("INSERT INTO samples VALUES (1)"))
            with pytest.raises(ValueError, match="cancel inner"):
                insert_then_cancel(database)
            outer.execute(text("INSERT INTO samples VALUES (3)"))
        with database.session() as session:
            assert list(session.scalars(text("SELECT value FROM samples ORDER BY value"))) == [1, 3]


def insert_then_cancel(database: StrategyDatabase) -> None:
    with database.session() as inner:
        inner.execute(text("INSERT INTO samples VALUES (2)"))
        raise ValueError("cancel inner")
