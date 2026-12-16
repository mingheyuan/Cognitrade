"""Normalize equivalent capital-flow columns at the provider/UZI boundary.

These aliases already represent CNY in the supported adapters. Raw TuShare
``net_amount`` (ten thousand CNY) and ``net_mf_amount`` (all-order net flow)
are deliberately not aliases. The adapter owns their conversion/definition.
"""
from __future__ import annotations

from datetime import date, datetime
import math

from research_system.common.records import iter_records
from research_system.common.timeutil import parse_date_object

POLICY = "main-flow-cny-latest-days-v1"
AMOUNT = "主力净流入-净额"
ALIASES = (AMOUNT, "主力净流入", "main_net_inflow")
SERIES = ("main_fund_flow_20d", "recent_flows", "money_flow")
GROUP = frozenset((*SERIES, "latest_flow", "main_5d", "main_20d", "main_flow_coverage"))


def _day(value: object) -> date | None:
    day = parse_date_object(value)
    if day is not None:
        return day
    text = str(value or "").strip().replace("/", "-")
    for fmt in ("%Y-%m-%d", "%Y%m%d"):
        try:
            day = datetime.strptime(text[:10], fmt).date()
        except ValueError:
            # Both dashed and compact days occur in cash-flow feeds.
            day = None
        else:
            break
    return day


def _amount(row):
    # Do not infer currency or magnitude from a value. These three provider
    # columns are CNY; unknown explicit units must not silently become CNY.
    if str(row.get("amount_unit") or "CNY").upper() not in {"CNY", "元", "人民币元"}:
        return None
    for key in ALIASES:
        value = row.get(key)
        if isinstance(value, bool):
            continue
        try:
            number = float(value.replace(",", "") if isinstance(value, str) else value)
        except (TypeError, ValueError, OverflowError):
            continue
        if math.isfinite(number):
            return number  # Actual zero is valid; missing is never zero.
    return None


def normalize_main_fund_flow(data: dict, *, as_of_date=None) -> dict:
    """Return a new input view; preserve vendor columns and other dimensions.

    Pick one series, de-duplicate trade dates, cut off future rows, then sort
    newest first. Native UZI uses [:5] in both feature extraction and scoring.
    Summaries must be derived from that same series, never another provider.
    """
    if not any(key in data for key in SERIES):
        return dict(data)
    cutoff = _day(as_of_date)
    selected = []
    selected_key = None
    for key in SERIES:
        rows = data.get(key)
        if not isinstance(rows, list):
            continue
        by_date = {}
        for row in iter_records(rows):
            day = next((d for name in ("日期", "交易日期", "trade_date", "date")
                        if (d := _day(row.get(name))) is not None), None)
            amount = _amount(row)
            if day is None or amount is None or (cutoff is not None and day > cutoff):
                continue
            # Duplicate rows must not count as extra trading days.
            by_date.setdefault(day, {**row, "日期": day.isoformat(), "date": day.isoformat(),
                                     AMOUNT: amount, "amount_unit": "CNY"})
        if by_date:
            selected = [by_date[d] for d in sorted(by_date, reverse=True)[:20]]
            selected_key = key
            break
    result = {key: value for key, value in data.items() if key not in GROUP}
    coverage = {"policy": POLICY, "status": "observed" if selected else "no_valid_observations",
                "amount_unit": "CNY", "order": "date_desc", "observed_days": len(selected),
                "latest_5_dates": [row["date"] for row in selected[:5]],
                "five_day_complete": len(selected) >= 5, "twenty_day_complete": len(selected) >= 20}
    if not selected:
        result.update(main_fund_flow_20d=[], recent_flows=[], money_flow=[],
                      latest_flow=None, main_5d="—", main_20d="—", main_flow_coverage=coverage)
        return result
    # Preserve the original selection marker when normalizing a second time.
    old = data.get("main_flow_coverage") or {}
    coverage["input_series"] = old.get("input_series", selected_key) if old.get("policy") == POLICY else selected_key
    coverage.update(start_date=selected[-1]["date"], end_date=selected[0]["date"])
    result.update(main_fund_flow_20d=selected, recent_flows=selected, money_flow=selected,
                  latest_flow=selected[0], main_flow_coverage=coverage,
                  main_20d=f"{sum(row[AMOUNT] for row in selected) / 1e8:+.2f}亿",
                  main_5d=(f"{sum(row[AMOUNT] for row in selected[:5]) / 1e8:+.2f}亿"
                           if len(selected) >= 5 else "—"))
    return result


def select_main_flow_observation(primary, secondary):
    """Keep a normalized history and all of its derived fields together."""
    primary_policy = (primary.get("main_flow_coverage") or {}).get("policy") == POLICY
    secondary_policy = (secondary.get("main_flow_coverage") or {}).get("policy") == POLICY
    if primary_policy and primary.get("main_fund_flow_20d"):
        return primary, {k: v for k, v in secondary.items() if k not in GROUP}
    if secondary_policy and secondary.get("main_fund_flow_20d"):
        return {k: v for k, v in primary.items() if k not in GROUP}, secondary
    return primary, secondary
