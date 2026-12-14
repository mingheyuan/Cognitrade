"""Shared LHB meanings for preferred and fallback sources.

Preserve both disclosed lists; pair identical observations across lists only
for amount aggregation. A public seat is not an ultimate investor identity.
"""
from __future__ import annotations

from collections import defaultdict
from decimal import Decimal, InvalidOperation
from typing import Any


def listing_day(row: dict[str, Any]) -> str:
    return str(row.get("上榜日") or row.get("trade_date") or row.get("date") or "").replace("-", "")[:8]


def _amount(row, side):
    value = row.get(f"{side}金额", row.get(f"{side}额"))
    try:
        number = Decimal(str(value))
        return number if number.is_finite() else None
    except (InvalidOperation, TypeError, ValueError):
        return None


def unique_seat_observations(records: list[dict]) -> tuple[list[dict], bool]:
    """Pair buy/sell repeats, keeping same-side anonymous seats distinct.

    Different reasons can cover overlapping one/three-day periods. Without
    period boundaries they cannot safely be added together.
    """
    buckets = defaultdict(lambda: defaultdict(list))
    reasons = defaultdict(set)
    for row in records:
        name = str(row.get("营业部名称") or row.get("交易营业部") or "").strip()
        reason = str(row.get("reason") or row.get("类型") or "")
        key = (listing_day(row), name, reason, _amount(row, "买入"), _amount(row, "卖出"))
        buckets[key][str(row.get("side", "unknown"))].append(row)
        reasons[(key[0], name)].add(reason)
    unique = []
    for sides in buckets.values():
        # The largest side contains the union after pairing identical amounts.
        # Do not collapse two equal-valued anonymous seats on the same list.
        rows = max(sides.values(), key=len)
        unique.extend(rows)
    return unique, any(len(values) > 1 for values in reasons.values())


def _is_sse_one_sided_row(row: dict[str, Any]) -> bool:
    """Shanghai Stock Exchange (SSE / STAR) LHB discloses buy-only for side='0' and sell-only for side='1'."""
    ts_code = str(row.get("ts_code") or "").strip().upper()
    if not ts_code.endswith(".SH"):
        return False
    side = str(row.get("side") or "").strip()
    if side == "0":
        return _amount(row, "买入") is not None and _amount(row, "卖出") is None
    if side == "1":
        return _amount(row, "卖出") is not None and _amount(row, "买入") is None
    return False


def _row_amounts(row: dict[str, Any]) -> tuple[Decimal | None, Decimal | None, bool]:
    buy, sell = _amount(row, "买入"), _amount(row, "卖出")
    if buy is not None and sell is not None:
        return buy, sell, False
    if _is_sse_one_sided_row(row):
        return (buy if buy is not None else Decimal(0)), (sell if sell is not None else Decimal(0)), True
    return buy, sell, False


def classify_lhb(records: list[dict], *, complete: bool) -> dict[str, Any]:
    from domain_packs.finance_ashare.subagents.uzi_panel_context import match_youzi_seats

    matches = match_youzi_seats(records)
    result: dict[str, Any] = {
        "matched_youzi": list(matches),
        "youzi_matches": matches,
        "matched_youzi_detail": {name: rows[:3] for name, rows in matches.items()},
        "matched_youzi_query_status": {
            "status": "success" if complete else "partial",
            "method": "native_uzi_seat_keywords",
            "seat_record_count": len(records), "result_count": len(matches),
        },
    }
    unique, overlapping = unique_seat_observations(records)
    resolved_rows = [(row, *_row_amounts(row)) for row in unique]
    valid_amounts = all(buy is not None and sell is not None for _, buy, sell, _ in resolved_rows)
    used_sse_one_sided = any(one_sided for _, _, _, one_sided in resolved_rows)
    if not complete or overlapping or not valid_amounts:
        result["lhb_amount_status"] = {
            "status": "insufficient_evidence",
            "reason": "incomplete_seat_queries" if not complete else
                      "overlapping_listing_periods" if overlapping else "missing_seat_amount",
        }
        return result
    matched_ids = {id(row) for rows in matches.values() for row in rows}
    groups = {name: {"buy": Decimal(0), "sell": Decimal(0), "records": []}
              for name in ("institutional", "youzi", "stock_connect", "unmatched_seat")}
    for row, buy_val, sell_val, _ in resolved_rows:
        name = str(row.get("营业部名称") or row.get("交易营业部") or "").strip()
        group = ("institutional" if "机构专用" in name else
                 "stock_connect" if any(label in name for label in ("深股通", "沪股通", "港股通")) else
                 "youzi" if id(row) in matched_ids else "unmatched_seat")
        groups[group]["buy"] += buy_val
        groups[group]["sell"] += sell_val
        groups[group]["records"].append(row)
    split = {}
    for name in ("institutional", "youzi"):
        buy, sell = groups[name]["buy"], groups[name]["sell"]
        split.update({f"{name}_buy": float(buy), f"{name}_sell": float(sell), f"{name}_net": float(buy - sell)})
    unknown_buy = groups["stock_connect"]["buy"] + groups["unmatched_seat"]["buy"]
    unknown_sell = groups["stock_connect"]["sell"] + groups["unmatched_seat"]["sell"]
    split.update(unclassified_buy=float(unknown_buy), unclassified_sell=float(unknown_sell),
                 unclassified_net=float(unknown_buy - unknown_sell))
    amount_status: dict[str, Any] = {"status": "success"}
    if used_sse_one_sided:
        amount_status["disclosure_rule"] = "sse_one_sided_seat_disclosure"
    result.update(inst_vs_youzi=split, lhb_amount_status=amount_status,
        unclassified_funds={
            "scope": "disclosed_buy_and_sell_top_seats; not_all_market_investors",
            "explanation": "机构仅按机构专用席位识别；游资仅计原生席位库命中的记录。股通通道和未命中席位不纳入游资；零金额仅表示已识别样本为空。",
            "groups": {name: {"buy": float(groups[name]["buy"]), "sell": float(groups[name]["sell"]),
                "net": float(groups[name]["buy"] - groups[name]["sell"]),
                "seat_record_count": len(groups[name]["records"]), "records": groups[name]["records"]}
                for name in ("stock_connect", "unmatched_seat")},
        },
        lhb_unique_seat_count=len(unique),
        buy_top_total=float(sum(group["buy"] for group in groups.values())),
        sell_top_total=float(sum(group["sell"] for group in groups.values())))
    return result
