"""Exercise page evidence, shared deadlines and the supported query clients."""

from datetime import date
from unittest.mock import patch

import pytest

from research_system.adapters.tushare import session
from research_system.adapters.tushare.client import create_tushare_client
from research_system.adapters.tushare.queries import Rows
from research_system.adapters.vendors import tushare_dimension_router
from research_system.adapters.vendors.institutional_query_budget import (
    QueryBudgetExceeded,
)


class _Rows:
    empty = False

    def __init__(self, records: Rows) -> None:
        self.records = records

    def to_dict(self, orient: str) -> Rows:
        assert orient == "records"
        return self.records


class _ExternalClient:
    def __init__(self) -> None:
        self.requests: Rows = []

    def query(self, api_name: str, fields: str = "", **params: object) -> _Rows:
        self.requests.append(params)
        if params["offset"] == 0:
            return _Rows([{"row": i} for i in range(1000)])
        return _Rows([{"row": 1000}])


def test_injected_client_keeps_each_page_and_window() -> None:
    assert tushare_dimension_router.DimensionQueries is session.DimensionQueries
    client = _ExternalClient()
    queries = session.DimensionQueries(client, date(2026, 9, 24))
    rows = queries.rows(
        "daily", paginate=True, start_date="20220101", end_date="20260924"
    )
    assert len(rows) == 1001
    assert rows[-1] == {"row": 1000}
    assert [request["offset"] for request in client.requests] == [0, 1000]
    assert [trace["result_count"] for trace in queries.queries] == [1000, 1]
    assert queries.queries[0]["query_window"] == {
        "start": "2022-01-01",
        "end": "2026-09-24",
    }
    assert queries.query_attempts == [
        {
            "api": "daily",
            "status": "success",
            "requests_sent": 2,
            "pages_received": 2,
            "raw_count": 1001,
        }
    ]


def test_expired_session_never_sends_a_request() -> None:
    client = _ExternalClient()
    queries = session.DimensionQueries(client, date(2026, 9, 24))
    queries.deadline = 0
    with pytest.raises(QueryBudgetExceeded):
        queries.rows("daily", paginate=True)
    assert not client.requests
    assert queries.query_attempts[0]["status"] == "budget_exhausted"
    assert queries.query_attempts[0]["requests_sent"] == 0


def test_owned_client_uses_only_the_remaining_timeout() -> None:
    client = create_tushare_client("fixture", endpoint="https://example.invalid")
    with (
        patch.object(client, "query", side_effect=TimeoutError("request interrupted")),
        patch.object(session, "monotonic", side_effect=[100.0, 119.0, 122.0]),
    ):
        queries = session.DimensionQueries(client, date(2026, 9, 24))
        with pytest.raises(QueryBudgetExceeded):
            queries.rows("daily")
    assert client.timeout == 3.0
    assert queries.query_attempts[0]["status"] == "budget_exhausted"
    assert queries.query_attempts[0]["pages_received"] == 0
