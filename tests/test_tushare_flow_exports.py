from datetime import date
from unittest.mock import Mock, patch

import pandas as pd

from research_system.adapters.tushare import capital_flow
from research_system.adapters.vendors import tushare_signal_adapter


def test_original_capital_flow_export() -> None:
    assert tushare_signal_adapter.TuShareCapitalFlowAdapter is capital_flow.TuShareCapitalFlowAdapter


def test_no_data_retains_the_fund_query_diagnostics() -> None:
    client = Mock(timeout=15.0)
    client.query.return_value = pd.DataFrame()
    with patch.object(capital_flow, "create_tushare_client", return_value=client):
        result = capital_flow.TuShareCapitalFlowAdapter("fixture").get_capital_flow_snapshot(
            symbol="002371", as_of_date=date(2026, 9, 24), institutional_budget_seconds=2.5
        )
    assert result["availability"] == "no_data"
    coverage = result["capital_flow_coverage"]
    assert isinstance(coverage, dict)
    history = coverage["institutional_history"]
    assert history["reserved_seconds"] == 2.5
    assert history["publication_cutoff"] == "2026-09-24"
    assert len(history["period_queries"]) == 8
    assert all(query["status"] == "query_success_empty" for query in history["period_queries"])
