"""Target-stock margin balances, disclosure visibility and auditable trend.

margin_detail has no guaranteed publication timestamp. In that case use the
exchange's next-trading-session pre-open disclosure rule conservatively at
09:30 Asia/Shanghai, explicitly as a bound, never as an observed publish time.
"""
from __future__ import annotations

from collections import Counter
from datetime import date, datetime, time, timedelta
from zoneinfo import ZoneInfo

from research_system.adapters.tushare.queries import query_rows, record_query_failure
from research_system.common.numbers import to_nonnegative_float
from research_system.contracts.providers import ProviderError

SHANGHAI = ZoneInfo("Asia/Shanghai")
POLICY = "capital-margin-akshare-v4"
GROUP = frozenset({"margin", "margin_recent", "margin_trend", "margin_trend_details", "margin_coverage"})
DISCLOSURE_RULE = "https://investor.szse.cn/knowledge/stock/margin/t20190724_568897.html"
API_DOCUMENT = "https://tushare.pro/document/2?doc_id=59"


def parse_margin_day(value):
    raw = str(value or "").replace("-", "")[:8]
    try:
        return date(int(raw[:4]), int(raw[4:6]), int(raw[6:8]))
    except (TypeError, ValueError):
        return None


def _timestamp(value):
    if isinstance(value, datetime):
        stamp = value
    else:
        try:
            stamp = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
        except ValueError:
            return None
    # Source timestamps without offsets refer to the exchange's local clock.
    return (stamp.replace(tzinfo=SHANGHAI) if stamp.tzinfo is None else stamp).astimezone(SHANGHAI)


def margin_cutoff(q):
    end = datetime.combine(q.target, time.max, SHANGHAI)
    supplied = getattr(q, "cutoff_at", None)
    if supplied is not None:
        stamp = _timestamp(supplied)
        if stamp is None:
            raise ValueError("invalid margin disclosure cutoff")
        return min(stamp, end)
    return min(datetime.now(SHANGHAI), end)


def margin_trend(rows):
    """Compare endpoints of up to 20 valid, unique published observations."""
    if len(rows) < 2:
        return {"margin_trend_details": {"status": "insufficient_observations", "observations": len(rows)}}
    first, last = rows[0], rows[-1]
    initial, latest = first["rzye"], last["rzye"]
    change = round(latest - initial, 2)
    direction = "up" if change > 0 else "down" if change < 0 else "flat"
    pct = round(change / initial * 100, 4) if initial > 0 else None
    label = {"up": "上升", "down": "下降", "flat": "持平"}[direction]
    amount = f"{abs(pct):.2f}%" if pct is not None else f"{abs(change):,.2f}元（期初为0，不计算百分比）"
    start, end = parse_margin_day(first["trade_date"]).isoformat(), parse_margin_day(last["trade_date"]).isoformat()
    return {
        "margin_trend": f"融资余额{label}{amount}（{start}～{end}，{len(rows)}条已披露记录）",
        "margin_trend_details": {
            "status": "calculated", "direction": direction,
            "method": "latest_minus_earliest_financing_balance", "metric": "rzye",
            "observations": len(rows), "max_observations": 20,
            "start_trade_date": start, "end_trade_date": end,
            "start_balance_cny": initial, "end_balance_cny": latest,
            "change_cny": change, "change_pct": pct, "amount_unit": "CNY",
            "percentage_status": "calculated" if initial > 0 else "zero_initial_balance",
        },
    }


def select_margin_observation(primary, secondary):
    """Keep rows, cutoff evidence and derived trend from the same endpoint."""
    if not ("margin_coverage" in primary or "margin_coverage" in secondary):
        return primary, secondary
    if primary.get("margin_recent"):
        return primary, {k: v for k, v in secondary.items() if k not in GROUP}
    if secondary.get("margin_recent"):
        return {k: v for k, v in primary.items() if k not in GROUP}, secondary
    if "margin_coverage" in primary:
        return primary, {k: v for k, v in secondary.items() if k not in GROUP}
    return primary, secondary


def collect_margin(q, ticker):
    start = q.target - timedelta(days=60)
    cutoff = margin_cutoff(q)
    try:
        raw = query_rows(q, "margin_detail", ts_code=ticker, start_date=start.strftime("%Y%m%d"),
                     end_date=q.target.strftime("%Y%m%d"))
    except ProviderError as exc:
        record_query_failure(exc)
        return {"margin_coverage": {**coverage_base(cutoff), "status": "request_failed"}}
    records = []
    if raw:
        try:
            records = query_rows(q, "trade_cal", exchange="SZSE" if ticker.endswith(".SZ") else "BSE" if ticker.endswith(".BJ") else "SSE",
                             start_date=start.strftime("%Y%m%d"), end_date=q.target.strftime("%Y%m%d"))
        except ProviderError as exc:
            # Calendar coverage is optional. Keep the dated rows without claiming a complete calendar.
            record_query_failure(exc)
    return project_margin(raw, ticker, q.target, cutoff, records)


def coverage_base(cutoff, api_document=API_DOCUMENT):
    return {"policy": POLICY, "cutoff_at": cutoff.isoformat(), "amount_unit": "CNY",
            "max_observations": 20, "publication_rule_source": DISCLOSURE_RULE,
            "api_document": api_document, "publication_time_note":
            "Exact source timestamps when supplied; otherwise next exchange session 09:30 is a conservative availability bound, not an observed timestamp."}


def project_margin(raw, ticker, target, cutoff, calendar_records, *,
                   source_interface="margin_detail", api_document=API_DOCUMENT, source_fields=None):
    """Shared symbol/date/balance validation and disclosure filter for all sources."""
    start = target - timedelta(days=60)
    coverage = coverage_base(cutoff, api_document)
    coverage["received_records"] = len(raw)
    excluded = Counter()
    candidates = []
    for row in raw:
        point = parse_margin_day(row.get("trade_date"))
        if row.get("ts_code") != ticker:
            excluded["other_security"] += 1
        elif point is None or not start <= point <= target:
            excluded["outside_trade_date_window"] += 1
        elif to_nonnegative_float(row.get("rzye")) is None:
            excluded["invalid_financing_balance"] += 1
        else:
            candidates.append(row)
    calendar, calendar_ok = {}, False
    if candidates:
        for row in calendar_records:
            point = parse_margin_day(row.get("cal_date"))
            flag = str(row.get("is_open"))
            if point is not None and start <= point <= target and flag in {"0", "1", "0.0", "1.0"}:
                calendar[point] = flag in {"1", "1.0"}
        expected = {start + timedelta(days=i) for i in range((target - start).days + 1)}
        calendar_ok = set(calendar) == expected
    sessions = sorted(point for point, opened in calendar.items() if opened)
    rows, conflicts = {}, set()
    for row in candidates:
        point = parse_margin_day(row["trade_date"])
        supplied = row.get("published_at") or row.get("publish_time")
        if supplied:
            published = _timestamp(supplied)
            if published is None or published.date() < point:
                excluded["invalid_publication_timestamp"] += 1
                continue
            exact = isinstance(supplied, datetime) or ":" in str(supplied)
            available = published if exact else datetime.combine(published.date(), time.max, SHANGHAI)
            basis = "source_publication_timestamp" if exact else "source_publication_date_end_upper_bound"
        else:
            if not calendar_ok:
                excluded["disclosure_calendar_unverified"] += 1
                continue
            next_session = next((s for s in sessions if s > point), None)
            if next_session is None:
                excluded["not_yet_disclosed_at_cutoff"] += 1
                continue
            available = datetime.combine(next_session, time(9, 30), SHANGHAI)
            basis, exact = "next_exchange_session_open_upper_bound", False
        if available > cutoff:
            excluded["not_yet_disclosed_at_cutoff"] += 1
            continue
        normalized = {**row, "trade_date": point.strftime("%Y%m%d"), "rzye": to_nonnegative_float(row["rzye"]),
                      "available_at": available.isoformat(), "publication_time_basis": basis,
                      "publication_time_exact": exact, "amount_unit": "CNY"}
        if point in rows and rows[point] != normalized:
            # No revision timestamps in this API: conflicting same-day rows
            # cannot be silently picked by response order.
            conflicts.add(point)
        rows[point] = normalized
    excluded["conflicting_same_day_records"] = len(conflicts)
    visible = [row for day, row in sorted(rows.items()) if day not in conflicts][-20:]
    coverage.update(status="available" if visible else "no_visible_observations", calendar_complete=calendar_ok,
                    observations=len(visible), excluded_records=dict(excluded),
                    observed_start=parse_margin_day(visible[0]["trade_date"]).isoformat() if visible else None,
                    observed_end=parse_margin_day(visible[-1]["trade_date"]).isoformat() if visible else None,
                    latest_available_at=visible[-1]["available_at"] if visible else None)
    result = {"margin_coverage": coverage}
    if not visible:
        return result
    result.update(margin=visible, margin_recent=visible, **margin_trend(visible))
    source = {"origin": "direct", "source_interface": source_interface, "source_fields": source_fields or ["ts_code", "trade_date", "rzye", "rqye", "rzrqye"],
              "coverage_scope": "target_stock_last20_disclosed_margin_observations", "amount_unit": "CNY",
              "publication_cutoff": cutoff.isoformat(), "publication_policy": POLICY}
    result["_field_provenance"] = {key: source for key in ("margin", "margin_recent")}
    for key in ("margin_trend", "margin_trend_details"):
        if key in result:
            result["_field_provenance"][key] = {**source, "origin": "derived", "method": "latest_minus_earliest_financing_balance"}
    return result
