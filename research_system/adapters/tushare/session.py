"""Track TuShare request budgets, pagination and per-interface evidence."""

from __future__ import annotations

from datetime import date, datetime
from time import monotonic
from typing import Any, NotRequired, Protocol, TypedDict, cast

from research_system.adapters.tushare.client import TushareClient
from research_system.adapters.tushare.mapping import frame_records
from research_system.adapters.tushare.queries import (
    QUERY_ERRORS,
    Rows,
    record_query_failure,
)
from research_system.adapters.vendors.provider_execution import safe_provider_error_type
from research_system.common.timeutil import parse_date_prefix_iso


class QueryClient(Protocol):
    def query(self, api_name: str, **params: Any) -> object: ...


class _TimedClient(QueryClient, Protocol):
    def set_timeout(self, timeout: float, /) -> None: ...


class _Attempt(TypedDict):
    api: str
    status: str
    requests_sent: int
    pages_received: int
    raw_count: int
    cause_type: NotRequired[str]


class DimensionQueries:
    cutoff_at: datetime | str | None = None
    institutional_budget_seconds: float
    institutional_coverage: dict[str, object]

    def __init__(self, client: QueryClient, target: date) -> None:
        self.client = client
        self.target = target
        self.deadline = monotonic() + 22
        self._foreign_quote_cache: dict[tuple[str, str, str], tuple[date, Rows]] = {}
        # External SDK clients may implement only the query method.
        self.request_timeout: float = (
            client.timeout
            if isinstance(client, TushareClient)
            else getattr(client, "timeout", 15.0)
        )
        self.query_attempts: list[_Attempt] = []
        self.errors: list[dict[str, str]] = []
        self.interfaces: list[str] = []
        self.queries: Rows = []

    def rows(
        self,
        api: str,
        *,
        optional: bool = False,
        paginate: bool = False,
        **params: object,
    ) -> Rows:
        from research_system.adapters.vendors.institutional_query_budget import (
            QueryBudgetExceeded,
        )

        result: Rows = []
        previous = None
        attempt: _Attempt = {
            "api": api,
            "status": "started",
            "requests_sent": 0,
            "pages_received": 0,
            "raw_count": 0,
        }
        self.query_attempts.append(attempt)
        try:
            for offset in range(0, 10000, 1000) if paginate else (0,):
                remaining = self.deadline - monotonic()
                if remaining <= 0:
                    raise QueryBudgetExceeded("source budget exceeded")
                self._limit_request_timeout(remaining)
                args = (
                    {**params, "limit": 1000, "offset": offset} if paginate else params
                )
                self.interfaces.append(api)
                attempt["requests_sent"] += 1
                page = frame_records(self.client.query(api, **args))
                attempt["pages_received"] += 1
                attempt["raw_count"] += len(page)
                self._record_page(api, len(page), offset if paginate else None, params)
                fingerprint = repr(page)
                if page and fingerprint == previous:
                    raise ValueError("pagination repeated page")
                previous = fingerprint
                result.extend(page)
                if not paginate or len(page) < 1000:
                    attempt["status"] = "success"
                    return result
            raise ValueError("pagination limit reached")
        except QUERY_ERRORS as exc:
            # A network timeout while there is still local budget is an
            # interface failure. A timeout capped by this deadline is budget
            # exhaustion, including an interrupted pagination request.
            import requests

            failure: Exception = exc
            if (
                isinstance(exc, (TimeoutError, requests.Timeout))
                and monotonic() >= self.deadline
            ):
                attempt["cause_type"] = safe_provider_error_type(exc)
                failure = QueryBudgetExceeded("source budget exceeded")
            attempt["status"] = (
                "budget_exhausted"
                if isinstance(failure, QueryBudgetExceeded)
                else "interface_failed"
            )
            self.errors.append(
                {"api": api, "error_type": safe_provider_error_type(failure)}
            )
            if optional:
                record_query_failure(failure)
                return []
            raise failure

    def _limit_request_timeout(self, remaining: float) -> None:
        if isinstance(self.client, TushareClient):
            self.client.set_timeout(min(self.request_timeout, remaining))
        # A third-party SDK may resolve arbitrary attributes as API methods.
        # Only a real timeout setter on its class can limit a request.
        elif hasattr(type(self.client), "set_timeout"):
            cast(_TimedClient, self.client).set_timeout(
                min(self.request_timeout, remaining)
            )

    def _record_page(
        self, api: str, size: int, offset: int | None, params: dict[str, object]
    ) -> None:
        self.queries.append(
            {
                "api": api,
                "result_count": size,
                "offset": offset,
                "query_window": {
                    "start": parse_date_prefix_iso(params.get("start_date")),
                    "end": parse_date_prefix_iso(params.get("end_date")),
                }
                if params.get("start_date") and params.get("end_date")
                else None,
                "period": parse_date_prefix_iso(params.get("period"))
                if params.get("period")
                else None,
                "publication_cutoff": self.target.isoformat(),
            }
        )
