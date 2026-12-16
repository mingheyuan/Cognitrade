"""Bounded, source-local fund history queries and their diagnostic states."""
import logging
from contextlib import contextmanager
from time import monotonic

from research_system.adapters.tushare.queries import QUERY_ERRORS
from research_system.adapters.tushare.session import DimensionQueries

from .provider_execution import safe_provider_error_type
from .uzi_request_timeout import remaining_request_budget

_LOGGER = logging.getLogger(__name__)
POLICY = "fund_history_reserved_budget_v1"
INSTITUTIONAL_BUDGETS = {"tushare_proxy": 45.0, "tushare": 30.0}
CAPITAL_FLOW_CHAIN_BUDGET_SECONDS = 170.0
CAPITAL_FLOW_COLLECTOR_BUDGET_SECONDS = 180.0
SOURCE_BUDGETS = {"tushare_proxy": 69.0, "tushare": 38.0, "akshare_margin": 45.0}


class QueryBudgetExceeded(TimeoutError):
    """The query was stopped by a local collection deadline, not empty data."""


@contextmanager
def institutional_query_budget(q):
    """Start the reservation after other fields; never extend an outer limit."""
    seconds = getattr(q, "institutional_budget_seconds", 45.0)
    parent = remaining_request_budget()
    allowed = min(seconds, max(0.0, parent - 1.0)) if parent is not None else seconds
    # Only the capital-flow caller assigns a reservation. External query sources
    # can lack both the reservation and an enclosing deadline.
    old = q.deadline if isinstance(q, DimensionQueries) else getattr(q, "deadline", None)
    if old is not None:
        q.deadline = monotonic() + allowed
    info = {"policy": POLICY, "reserved_seconds": seconds,
            "effective_seconds": round(allowed, 3)}
    started = monotonic()
    try:
        yield info
    finally:
        info["elapsed_seconds"] = round(monotonic() - started, 3)
        if old is not None:
            q.deadline = old


def read_fund_period(q, ticker, period):
    started = monotonic()
    attempts = q.query_attempts if isinstance(q, DimensionQueries) else getattr(q, "query_attempts", [])
    before = len(attempts)
    info = {"period": f"{period[:4]}-{period[4:6]}-{period[6:]}",
            "status": "query_success", "raw_count": 0}
    rows = []
    try:
        rows = q.rows("fund_portfolio", symbol=ticker, period=period, paginate=True)
        info.update(status="query_success" if rows else "query_success_empty", raw_count=len(rows))
    except QueryBudgetExceeded as exc:
        info.update(status="budget_exhausted", error_type=safe_provider_error_type(exc))
    except QUERY_ERRORS as exc:
        category = safe_provider_error_type(exc)
        _LOGGER.warning("tushare.fund_period failed type=%s", category)
        info.update(status="interface_failed", error_type=category)
    calls = attempts[before:]
    if calls:
        call = calls[-1]
        info.update(requests_sent=call["requests_sent"], pages_received=call["pages_received"],
                    raw_count=call["raw_count"], pagination_complete=call["status"] == "success")
        if call.get("cause_type"):
            info["cause_type"] = call["cause_type"]
    info["elapsed_seconds"] = round(monotonic() - started, 3)
    # A failed page invalidates the entire quarterly sum. Never aggregate a
    # first-page subset as though all fund disclosures had been received.
    info["discarded_partial_count"] = info["raw_count"] if info["status"] in {"budget_exhausted", "interface_failed"} else 0
    return rows, info


def select_institutional_observation(primary, secondary):
    """Keep one source's series, raw evidence and coverage statement together."""
    def coverage(data):
        return (data.get("capital_flow_coverage") or {}).get("institutional_history") or {}

    def without(data):
        result = {k: v for k, v in data.items() if k not in {"institutional_history", "institutional_fund_holdings"}}
        if "capital_flow_coverage" in result:
            result["capital_flow_coverage"] = {k: v for k, v in result["capital_flow_coverage"].items()
                                                if k != "institutional_history"}
        if "_field_provenance" in result:
            result["_field_provenance"] = {k: v for k, v in result["_field_provenance"].items()
                if k.split(".")[0] not in {"institutional_history", "institutional_fund_holdings"}}
        return result

    if not (coverage(primary).get("policy") == POLICY or coverage(secondary).get("policy") == POLICY):
        return primary, secondary
    if primary.get("institutional_history"):
        return primary, without(secondary)
    if secondary.get("institutional_history") and coverage(secondary).get("policy") == POLICY:
        return without(primary), secondary
    return (primary, without(secondary)) if coverage(primary) else (without(primary), secondary)
