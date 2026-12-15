"""Disclosed shareholder counts and three consecutive quarter-on-quarter changes.

Keep irregular disclosures as facts, but only exact calendar quarter ends may
support the quarterly signal. Three changes require four consecutive endpoints.
"""
from __future__ import annotations

import calendar
import math
from collections import Counter
from datetime import date, timedelta

from research_system.adapters.tushare.queries import query_rows, record_query_failure
from research_system.contracts.providers import ProviderError

POLICY = "holder-quarter-history-v1"
LOOKBACK_DAYS = 1096
GROUP = frozenset({"holder_count_history", "shareholder_counts", "holder_count_quarterly",
                   "holders_trend", "holders_trend_basis", "holder_count_coverage"})


def _day(value):
    raw = str(value or "").replace("-", "")[:8]
    try:
        return date(int(raw[:4]), int(raw[4:6]), int(raw[6:8]))
    except (ValueError, TypeError):
        return None


def _count(value):
    if isinstance(value, bool):
        return None
    try:
        number = float(str(value).replace(",", ""))
        return int(number) if math.isfinite(number) and number > 0 and number.is_integer() else None
    except (ValueError, TypeError):
        return None


def _quarter_end(day):
    return day.month in (3, 6, 9, 12) and day.day == calendar.monthrange(day.year, day.month)[1]


def _previous_quarter(day):
    month = day.month - 3
    year = day.year
    if month <= 0:
        month += 12
        year -= 1
    return date(year, month, calendar.monthrange(year, month)[1])


def quarterly_trend(rows, *, anchor=None):
    quarters = {r["日期"]: r for r in rows if _quarter_end(_day(r["日期"]))}
    latest = anchor or (max(quarters) if quarters else None)
    expected = []
    if latest:
        day = _day(latest)
        for _ in range(4):
            expected.append(day.isoformat())
            day = _previous_quarter(day)
        expected.reverse()
    missing = [day for day in expected if day not in quarters]
    basis = {"method": "three_consecutive_quarter_on_quarter_changes", "required_quarter_ends": 4,
             "required_changes": 3, "expected_quarter_ends": expected, "missing_quarter_ends": missing,
             "latest_reported_quarter": latest, "quarterly_observations": len(quarters),
             "continuous_three_quarter_trend_verified": False, "changes": []}
    if not expected or missing:
        basis["status"] = "insufficient_quarter_history"
        return {"holders_trend": "证据不足（缺少连续4个季度末数据）", "holders_trend_basis": basis}
    sequence = [quarters[day] for day in expected]
    for previous, current in zip(sequence, sequence[1:]):
        delta = current["股东户数"] - previous["股东户数"]
        basis["changes"].append({"from": previous["日期"], "to": current["日期"],
            "previous_count": previous["股东户数"], "current_count": current["股东户数"],
            "change_count": delta, "change_pct": round(delta / previous["股东户数"] * 100, 4)})
    changes = [r["change_count"] for r in basis["changes"]]
    direction = ("down" if all(v < 0 for v in changes) else "up" if all(v > 0 for v in changes)
                 else "flat" if all(v == 0 for v in changes) else "mixed")
    basis.update(status="calculated", direction=direction, continuous_three_quarter_trend_verified=True)
    return {"holders_trend": {"down": "连续3个季度下降", "up": "连续3个季度上升",
                              "flat": "连续3个季度持平", "mixed": "近3个季度波动"}[direction],
            "holders_trend_basis": basis}


def collect_holder_history(q, ticker):
    start = q.target - timedelta(days=LOOKBACK_DAYS)
    coverage = {"policy": POLICY, "history_start": start.isoformat(), "history_end": q.target.isoformat(),
                "publication_cutoff": q.target.isoformat(), "publication_precision": "date",
                "history_limit": "all_visible_observations_in_1096_days", "count_unit": "households"}
    try:
        # Input end_date bounds announcement dates; output end_date is the
        # observation date. Check both locally, including revised disclosures.
        source = query_rows(q, "stk_holdernumber", ts_code=ticker, start_date=start.strftime("%Y%m%d"),
                        end_date=q.target.strftime("%Y%m%d"), paginate=True)
    except ProviderError as exc:
        record_query_failure(exc)
        coverage["status"] = "request_failed"
        return {"holder_count_coverage": coverage}
    excluded = Counter()
    visible = {}
    for row in source:
        if row.get("ts_code") != ticker:
            excluded["other_symbol"] += 1
            continue
        day = _day(row.get("end_date"))
        announcements = [_day(row.get("ann_date"))]
        if row.get("f_ann_date"):
            announcements.append(_day(row["f_ann_date"]))
        if not day or not start <= day <= q.target:
            excluded["invalid_or_outside_observation_window"] += 1
            continue
        if not all(announcements) or max(announcements) > q.target:
            excluded["missing_or_future_announcement"] += 1
            continue
        announced = max(announcements)
        visible.setdefault(day, []).append((announced, row))
    rows = []
    for day, versions in visible.items():
        latest = max(stamp for stamp, _ in versions)
        versions = [r for stamp, r in versions if stamp == latest]
        counts = {_count(r.get("holder_num")) for r in versions}
        if None in counts or len(counts) != 1:
            excluded["invalid_or_conflicting_latest_count"] += 1
            continue
        count = counts.pop()
        row = max(versions, key=lambda r: str(r.get("ann_date")))
        rows.append({**row, "日期": day.isoformat(), "股东户数": count, "股东户数-本次": count,
                     "holder_num": count, "effective_ann_date": latest.isoformat(), "count_unit": "households"})
    rows.sort(key=lambda r: r["日期"], reverse=True)
    quarters = [r for r in rows if _quarter_end(_day(r["日期"]))]
    reported_quarters = [day.isoformat() for day in visible if _quarter_end(day)]
    coverage.update(status="available" if rows else "no_visible_observations", source_records=len(source),
                    observed_records=len(rows), quarter_end_records=len(quarters), excluded_records=dict(excluded))
    if not rows:
        return {"holder_count_coverage": coverage}
    result = {"holder_count_history": rows, "shareholder_counts": rows, "holder_count_quarterly": quarters,
              "holder_count_coverage": coverage,
              **quarterly_trend(rows, anchor=max(reported_quarters) if reported_quarters else None)}
    coverage["quarterly_status"] = result["holders_trend_basis"]["status"]
    coverage["missing_quarter_ends"] = result["holders_trend_basis"]["missing_quarter_ends"]
    direct = {"origin": "direct", "source_interface": "stk_holdernumber",
              "source_fields": ["ts_code", "end_date", "ann_date", "holder_num"],
              "observed_date": rows[0]["日期"], "publication_cutoff": q.target.isoformat(),
              "coverage_scope": "target_stock_visible_holder_counts_1096_days", "count_unit": "households"}
    result["_field_provenance"] = {key: {**direct, **({"origin": "derived",
        "method": "three_consecutive_quarter_on_quarter_changes"} if key in ("holders_trend", "holders_trend_basis") else {})}
        for key in GROUP if key in result}
    return result


def select_holder_observation(primary, secondary):
    """Never join one source's series with another source's quarterly signal."""
    def without_group(data):
        result = {k: v for k, v in data.items() if k not in GROUP}
        if "_field_provenance" in result:
            result["_field_provenance"] = {k: v for k, v in result["_field_provenance"].items()
                                            if k.split(".")[0] not in GROUP}
        return result

    if not ("holder_count_coverage" in primary or "holder_count_coverage" in secondary):
        return primary, secondary
    if primary.get("holder_count_history"):
        return primary, without_group(secondary)
    if secondary.get("holder_count_history"):
        return without_group(primary), secondary
    return primary, without_group(secondary)
