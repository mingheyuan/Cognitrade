"""Run pinned native technical calculations on an already acquired OHLCV series.

The native module's network/import leaves are excluded, not patched globally.
Its indicator, chart and presentation functions execute unchanged in a private
namespace, so historical collection cannot accidentally request today's chips.
"""
from __future__ import annotations

import ast
import math
from calendar import monthrange
from datetime import date
from functools import lru_cache
from pathlib import Path
from statistics import mean
from types import SimpleNamespace


@lru_cache(maxsize=1)
def _native_kline_quality():
    source = Path(__file__).resolve().parents[3] / "domain_packs/finance_ashare/vendor/uzi_3_9_2/scripts/lib/kline_quality.py"
    ns: dict = {}
    exec(compile(source.read_text(encoding="utf-8"), str(source), "exec"), ns)
    return ns["clean_kline_rows"]


@lru_cache(maxsize=1)
def _native_code():
    source = Path(__file__).resolve().parents[3] / "domain_packs/finance_ashare/vendor/uzi_3_9_2/scripts/fetch_kline.py"
    tree = ast.parse(source.read_text(encoding="utf-8"), filename=str(source))
    functions = {"_ema", "_ma", "_rsi", "_kdj", "_obv", "_williams_r", "_stage", "_vcp_score",
                 "compute_indicators", "_extract_for_viz", "main"}
    selected = [node for node in tree.body if
                isinstance(node, ast.FunctionDef) and node.name in functions or
                isinstance(node, ast.Assign) and any(isinstance(t, ast.Name) and t.id == "STAGE_LABEL" for t in node.targets)]
    if {node.name for node in selected if isinstance(node, ast.FunctionDef)} != functions:
        raise ValueError("native_kline_functions_changed")
    return compile(ast.Module(body=selected, type_ignores=[]), str(source), "exec")


def native_kline_data(bars: list[dict]) -> dict:
    """Only calculate on complete, finite bars; never invent missing OHLCV."""
    if not bars:
        return {}
    normalized = []
    for row in bars:
        out = {"日期": row.get("date") or row.get("trade_date") or row.get("日期")}
        for native, keys in {
            "开盘": ("open", "开盘", "Open"), "收盘": ("close", "收盘", "Close"),
            "最高": ("high", "最高", "High"), "最低": ("low", "最低", "Low"),
            "成交量": ("volume", "vol", "成交量", "Volume"),
        }.items():
            value = next((row[k] for k in keys if row.get(k) is not None), None)
            try:
                if isinstance(value, bool):
                    return {}
                value = float(value)
            except (TypeError, ValueError):
                return {}
            if not math.isfinite(value) or value < 0 or native != "成交量" and value == 0:
                return {}
            out[native] = value
        normalized.append(out)
    namespace = {
        "mean": mean,
        "clean_kline_rows": _native_kline_quality(),
        "ds": SimpleNamespace(fetch_kline=lambda _: normalized),
        "parse_ticker": lambda ticker: SimpleNamespace(full=ticker),
        "fetch_chip_distribution": lambda _: {},
    }
    exec(_native_code(), namespace)
    data = namespace["main"]("retained-series")["data"]
    # Existing native declaration aliases. All calculations above are still
    # native (including partial-window MA and the native simple-average RSI).
    for key in ("ma5", "ma20", "ma60"):
        if key in data["indicators"]:
            data[key] = data["indicators"][key]
    return data


def rolling_price_changes(bars: list[dict], *, as_of_date: date) -> dict:
    """Calendar-month returns on one price basis; never substitute a shorter window."""
    series = sorted((date.fromisoformat(str(row["date"])), float(row["close"]))
                    for row in bars if date.fromisoformat(str(row["date"])) <= as_of_date)
    if not series:
        return {}
    if any(not math.isfinite(close) or close <= 0 for _, close in series):
        return {}
    end_date, end_close = series[-1]
    result = {}
    provenance = {}
    for months in (1, 3):
        year, month = divmod(as_of_date.year * 12 + as_of_date.month - 1 - months, 12)
        month += 1
        boundary = date(year, month, min(as_of_date.day, monthrange(year, month)[1]))
        eligible = [(day, close) for day, close in series if day <= boundary]
        if not eligible:
            continue
        anchor_date, anchor_close = eligible[-1]
        field = f"price_change_{months}m"
        result[field] = (end_close / anchor_close - 1) * 100
        provenance[field] = {
            "origin": "derived", "method": "(end_close / anchor_close - 1) * 100",
            "source_fields": ["kline_daily[].date", "kline_daily[].close"],
            "unit": "percent", "requested_as_of_date": as_of_date.isoformat(),
            "calendar_anchor_date": boundary.isoformat(), "anchor_date": anchor_date.isoformat(),
            "end_date": end_date.isoformat(), "anchor_close": anchor_close, "end_close": end_close,
            "anchor_rule": "last_available_trading_day_on_or_before_calendar_boundary",
        }
    if provenance:
        result["_field_provenance"] = provenance
    return result
