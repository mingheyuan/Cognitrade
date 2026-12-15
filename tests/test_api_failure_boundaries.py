"""API failure boundaries use local run directories and deterministic provider doubles."""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import closing
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, call, patch

import pandas as pd
import pytest

from domain_packs.finance_ashare.tools.fund_master import FundSecurityMaster
from domain_packs.finance_ashare.tools.security_master import AShareSecurityMaster
from research_system.api.agent_os_run_service import AgentOSRunService
from research_system.api.finance_market_data_service import (
    FinanceMarketDataError,
    FinanceMarketDataService,
)
from research_system.api.fund_holding_report_service import FundHoldingReportService
from research_system.market_data.service import MarketDataServiceError
from research_system.runtime.agent_os import AgentOS
from research_system.runtime.storage.jsonl import write_json
from research_system.runtime.storage.runs.run_store import RunStore
from research_system.schemas.protocol import ProgressState, ResponseEnvelope


@pytest.fixture
def market(tmp_path: Path) -> FinanceMarketDataService:
    return FinanceMarketDataService(
        cache_root=tmp_path,
        fund_master=FundSecurityMaster(catalog_loader=list),
        security_master=AShareSecurityMaster(universe_loader=list),
    )


def test_bundle_alias_only_after_a_missing_publication(market: FinanceMarketDataService) -> None:
    database = Mock()
    market.bind_market_data_center(database)
    query = database.get_workspace_market_data
    query.side_effect = [
        MarketDataServiceError("published_bundle_missing", "no bare symbol"),
        {"symbol": "600519.SH"},
    ]
    assert market.get_market_data("600519")["symbol"] == "600519.SH"
    assert query.call_args_list == [
        call(symbol="600519", as_of_date=None),
        call(symbol="600519.SH", as_of_date=None),
    ]
    query.reset_mock()
    failure = MarketDataServiceError("bundle_invalid", "invalid manifest")
    query.side_effect = failure
    with pytest.raises(FinanceMarketDataError) as caught:
        market.get_market_data("600519")
    assert caught.value.code == failure.code
    assert caught.value.__cause__ is failure
    query.assert_called_once()


def test_failed_nav_has_no_stock_substitute(
    market: FinanceMarketDataService, caplog: pytest.LogCaptureFixture
) -> None:
    with (
        patch("akshare.fund_open_fund_info_em", side_effect=TimeoutError("private URL")),
        patch.object(market, "get_quote") as stock,
        pytest.raises(FinanceMarketDataError) as caught,
    ):
        market.get_realtime_quote("020464", asset_type="otc_fund")
    assert caught.value.code == "quote_unavailable"
    assert "quotes.fund_nav failed type=TimeoutError count=" in caplog.text
    assert "private URL" not in caplog.text
    stock.assert_not_called()


def test_independent_etf_requests_and_history(
    market: FinanceMarketDataService, caplog: pytest.LogCaptureFixture
) -> None:
    with (
        patch("akshare.fund_etf_category_sina", side_effect=[OSError(), pd.DataFrame()]) as categories,
        patch("akshare.fund_etf_hist_em", return_value=pd.DataFrame([{"收盘": 2.1}])) as history,
    ):
        quote = market.get_live_quote("510300")
    assert quote["latest_price"] == 2.1
    assert quote["source"]["provider_id"] == "akshare_fund_etf_hist_em"
    assert categories.call_args_list == [call(symbol="ETF基金"), call(symbol="LOF基金")]
    history.assert_called_once()
    assert "quotes.etf_category failed type=OSError count=" in caplog.text


def test_unavailable_quote_uses_published_price_but_internal_errors_propagate(
    market: FinanceMarketDataService, caplog: pytest.LogCaptureFixture
) -> None:
    unavailable = FinanceMarketDataError("quote_unavailable", "no quote")
    with (
        patch.object(market, "get_live_quote", side_effect=[unavailable, RuntimeError("collector failed")]),
        patch.object(market, "get_quote", return_value={"latest_price": 42.0}) as published,
    ):
        assert market.get_realtime_quote("600519")["latest_price"] == 42.0
        with pytest.raises(RuntimeError, match="collector failed"):
            market.get_realtime_quote("600519")
    published.assert_called_once_with("600519", refresh=False)
    assert "quotes.refresh failed" in caplog.text


@pytest.fixture
def runs(tmp_path: Path) -> Iterator[AgentOSRunService]:
    agent = Mock(spec=AgentOS)
    agent.settings = SimpleNamespace(runs_root=tmp_path)
    agent.run_store = RunStore(tmp_path)
    (tmp_path / "child").mkdir()
    with closing(AgentOSRunService(agent)) as service:
        yield service


def test_failed_artifact_count_is_not_reported_as_zero(runs: AgentOSRunService) -> None:
    runs.agent_os.inspect_run.return_value = {
        "mode": "core",
        "snapshot": {"run_id": "child", "request_id": "req", "thread_id": "thread"},
        "artifacts": [],
    }
    runs.agent_os.count_artifacts.side_effect = OSError("cannot read artifact board")
    with pytest.raises(OSError, match="artifact board"):
        runs.metrics("child")
    runs.agent_os.inspect_run.assert_called_once_with("child", include_artifacts=False)


def test_lease_write_failure_allows_later_claim(runs: AgentOSRunService, tmp_path: Path) -> None:
    with patch("json.dump", side_effect=OSError("disk full")), pytest.raises(OSError, match="disk full"):
        runs._claim_background_lease("child")
    assert not (tmp_path / "child" / "agent_os_worker_lease.json").exists()
    assert runs._claim_background_lease("child")
    assert not runs._claim_background_lease("child")


def test_chat_transport_failure_is_visible_after_commit(
    runs: AgentOSRunService, tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    write_json(tmp_path / "child" / "request.json", {"constraints": {"background": True}, "thread_id": "thread"})
    response = ResponseEnvelope(
        request_id="req",
        run_id="child",
        message="done",
        status="completed",
        progress=ProgressState(status_message="done", percent=100),
    )
    callback = Mock(side_effect=ConnectionError("chat offline"))
    runs.bind_chat_completion(callback)
    runs._persist_background_response(response)
    callback.assert_called_once_with(thread_id="thread", response=response)
    assert response.status == "completed"
    assert "runs.notify_chat failed type=ConnectionError count=" in caplog.text


def test_cancelling_one_unavailable_child_does_not_skip_the_next(
    runs: AgentOSRunService, caplog: pytest.LogCaptureFixture
) -> None:
    batch = {"holdings": [{"status": "running", "child_run_id": key} for key in ("one", "two")]}
    backend = Mock()
    backend.cancel.side_effect = [FileNotFoundError("gone"), {"status": "cancelled"}]
    with (
        closing(FundHoldingReportService(
            settings=runs.agent_os.settings, agent_os=runs.agent_os, run_service=backend,
        )) as service,
        patch.object(service, "_load_batch", return_value=batch),
        patch.object(service, "_refresh_parent_status"),
        patch.object(service, "_write_batch"),
        patch.object(service, "detail", return_value=batch),
    ):
        assert service.cancel("batch")["cancel_requested"] is True
    assert [entry.args[0] for entry in backend.cancel.call_args_list] == ["one", "two"]
    assert "holdings.cancel_child failed type=FileNotFoundError count=" in caplog.text
