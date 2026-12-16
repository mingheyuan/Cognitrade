"""Host contract normalization, quantitative anomaly checks, and anti-false-negative guard for 18_trap.

Pinned native fetch_trap_signals.py has two structural flaws:
1. Field-name mismatch: emits trap_score / signals_hit_detail / high_risk_kw / trap_level
   instead of registry/renderer contract fields risk_score / pump_dump_signals / warning_flags / trap_likelihood.
2. Dangerous false negative: when DDGS search is blocked or returns 0 snippets across all 8 queries,
   native code computes n_hits=0 and emits trap_score=9 / trap_level="🟢 安全".

This module preserves pinned vendor files unchanged while enforcing contract alignment,
running deterministic PIT-safe quantitative anomaly checks on supplementary_inputs,
and refusing to declare a stock safe when social-promotion search coverage is zero.
"""
from __future__ import annotations

from collections.abc import Iterable
from copy import deepcopy
from typing import Any, TypedDict, cast

from research_system.common.numbers import to_float
from research_system.common.records import iter_records, parse_optional_record

POLICY = "trap-quant-and-search-guard-v1"


class _TrapSignals(TypedDict):
    policy: str
    quant_kline_checked: bool
    quant_financials_checked: bool
    quant_checks_complete: bool
    metrics: dict[str, object]
    pump_dump_signals: list[str]
    warning_flags: list[str]


def evaluate_quant_trap_signals(supplementary_inputs: object) -> _TrapSignals:
    """Deterministic PIT-safe quantitative pump-dump & fundamental-mismatch checks."""
    inputs = supplementary_inputs if isinstance(supplementary_inputs, dict) else {}
    bars = [r for r in (inputs.get("price_history") or []) if isinstance(r, dict)]
    fins = [r for r in (inputs.get("financial_indicators") or []) if isinstance(r, dict)]

    pump_signals: list[str] = []
    warning_flags: list[str] = []
    metrics: dict[str, object] = {
        "bars_count": len(bars),
        "financial_periods_count": len(fins),
    }

    closes = [to_float(r.get("close")) for r in bars]
    closes = [c for c in closes if c is not None and c > 0]
    pct_chgs = [to_float(r.get("pct_chg")) for r in bars]
    pct_chgs = [p for p in pct_chgs if p is not None]

    ret_20d: float | None = None
    max_drawdown_from_peak: float | None = None
    if len(closes) >= 2:
        window = closes[-20:] if len(closes) >= 20 else closes
        ret_20d = round((window[-1] / window[0] - 1.0) * 100.0, 2)
        peak_idx = max(range(len(window)), key=lambda i: window[i])
        peak_val = window[peak_idx]
        trough_after_peak = min(window[peak_idx:]) if peak_idx < len(window) else peak_val
        max_drawdown_from_peak = round((trough_after_peak / peak_val - 1.0) * 100.0, 2)
        runup_to_peak = round((peak_val / window[0] - 1.0) * 100.0, 2)
        limit_up_days = sum(1 for p in pct_chgs[-20:] if p >= 9.5)
        metrics.update(
            window_days_evaluated=len(window),
            window_return_pct=ret_20d,
            runup_to_peak_pct=runup_to_peak,
            drawdown_after_peak_pct=max_drawdown_from_peak,
            limit_up_days_20d=limit_up_days,
        )
        # Pump-and-dump shape: rapid surge (>=40% run-up) followed by sharp drop (<= -15%)
        if runup_to_peak >= 40.0 and max_drawdown_from_peak <= -15.0:
            msg = f"量价急拉急跌信号：近{len(window)}交易日最大冲高+{runup_to_peak:.1f}%后回撤{max_drawdown_from_peak:.1f}%"
            pump_signals.append(msg)
            warning_flags.append("K线异常拉升后急跌（量价异动）")
        elif limit_up_days >= 4:
            msg = f"短期连续涨停异动：近20交易日出现{limit_up_days}次涨停（涨幅≥9.5%）"
            pump_signals.append(msg)
            warning_flags.append(f"近20日{limit_up_days}次涨停异动")

    latest_roe: float | None = None
    latest_np_yoy: float | None = None
    if fins:
        latest_fin = fins[0]
        latest_roe = to_float(latest_fin.get("roe"))
        if latest_roe is None:
            latest_roe = to_float(latest_fin.get("roe_waa"))
        latest_np_yoy = to_float(latest_fin.get("netprofit_yoy"))
        metrics.update(
            latest_financial_period=latest_fin.get("end_date"),
            latest_roe=latest_roe,
            latest_netprofit_yoy=latest_np_yoy,
        )
        if ret_20d is not None and ret_20d >= 30.0:
            if latest_roe is not None and latest_roe < 0:
                msg = f"基本面与涨幅脱节：最新ROE为负({latest_roe:.2f}%)但近期上涨+{ret_20d:.1f}%"
                pump_signals.append(msg)
                warning_flags.append("亏损状态下股价大幅拉升")
            elif latest_np_yoy is not None and latest_np_yoy <= -50.0:
                msg = f"基本面与涨幅脱节：归母净利同比{latest_np_yoy:.1f}%但近期上涨+{ret_20d:.1f}%"
                pump_signals.append(msg)
                warning_flags.append("业绩大幅下滑期间股价急涨")

    return {
        "policy": POLICY,
        "quant_kline_checked": len(closes) >= 2,
        "quant_financials_checked": bool(fins),
        "quant_checks_complete": len(closes) >= 2 and bool(fins),
        "metrics": metrics,
        "pump_dump_signals": pump_signals,
        "warning_flags": warning_flags,
    }


def _social_search_coverage(data: dict[str, Any]) -> tuple[int, list[str], list[str]]:
    """Inspect native DDGS snippets and hits; distinguish covered queries from empty/blocked."""
    snippets = data.get("snippets")
    covered = 0
    if isinstance(snippets, dict):
        for key, rows in snippets.items():
            if not str(key).startswith("signal_") or not isinstance(rows, list):
                continue
            valid = [
                r for r in rows
                if isinstance(r, dict) and "error" not in r
                and (str(r.get("title") or "").strip() or str(r.get("body") or "").strip())
            ]
            if valid:
                covered += 1

    social_signals: list[str] = []
    social_flags: list[str] = []
    for item in iter_records(data.get("signals_hit_detail") or []):
        name = str(item.get("name") or "").strip()
        kws = [str(k) for k in cast(Iterable[object], item.get("evidence_kws") or []) if str(k).strip()]
        if name:
            desc = f"{name}（命中词：{', '.join(kws)}）" if kws else name
            social_signals.append(desc)
            social_flags.append(name)
    return covered, social_signals, social_flags


def normalize_trap_result(result: Any, *, as_of_date=None) -> Any:
    """Align 18_trap output to native contract fields and prevent false-safe verdicts."""
    envelope = parse_optional_record(result)
    if envelope is None or envelope.get("error") or envelope.get("_timeout"):
        return result
    raw_data = parse_optional_record(envelope.get("data"))
    if raw_data is None:
        return result

    data = deepcopy(raw_data)
    quant = evaluate_quant_trap_signals(data.get("supplementary_inputs"))
    social_covered, social_signals, social_flags = _social_search_coverage(data)

    all_signals = list(dict.fromkeys([*quant["pump_dump_signals"], *social_signals]))
    all_flags = list(dict.fromkeys([*quant["warning_flags"], *social_flags]))
    quant_hits = len(quant["pump_dump_signals"])
    social_hits = len(social_signals)
    total_hits = len(all_signals)

    # TrapRenderer expects risk_score on a 0-100 scale (higher = riskier: >60 high, >30 medium, <=30 low).
    # Never fabricate a low-risk score or "🟢 安全" verdict when social search coverage is 0/8!
    social_sufficient = social_covered >= 6
    if total_hits > 0:
        risk_score = min(100, quant_hits * 35 + social_hits * 15)
        if risk_score > 60:
            likelihood = "高风险（触发多项异常/推广信号）"
        elif risk_score > 30:
            likelihood = "中风险（存在异常信号，需重点核查）"
        else:
            likelihood = "低-中风险（存在少量异常信号）"
        if not social_sufficient:
            likelihood += f"；注：社媒喊单检索仅覆盖 {social_covered}/8 项"
    elif social_sufficient and quant["quant_checks_complete"]:
        risk_score = 0
        likelihood = "低风险（量价、财报与社媒检索均未见明显杀猪盘信号）"
    else:
        # Critical anti-false-negative guard: do NOT output 0/9 safe score when social search failed/skipped!
        risk_score = None
        quant_note = (
            "量价与财报量化核验未见异常"
            if quant["quant_checks_complete"]
            else "量价核验未见异常（缺少财报输入）"
            if quant["quant_kline_checked"]
            else "量价/财报量化输入不完整"
        )
        mode_note = "历史补采未执行实时社媒检索" if as_of_date is not None else f"社媒喊单检索仅覆盖 {social_covered}/8 项（搜索受限/待统一搜索层）"
        likelihood = f"未完成全面排查（{quant_note}；{mode_note}，不作安全结论）"
        # Neutralize misleading native safe defaults so downstream readers never mistake blocked search for safe.
        if data.get("trap_level") == "🟢 安全":
            data["trap_level"] = "⚪ 未完成排查（检索受限）"
        if data.get("trap_score") == 9 and social_covered == 0:
            data["trap_score"] = None

    data["risk_score"] = risk_score
    data["pump_dump_signals"] = all_signals
    data["warning_flags"] = all_flags
    data["trap_likelihood"] = likelihood
    data["trap_quant_checks"] = quant
    data["trap_coverage"] = {
        "policy": POLICY,
        "quant_kline_checked": quant["quant_kline_checked"],
        "quant_financials_checked": quant["quant_financials_checked"],
        "quant_checks_complete": quant["quant_checks_complete"],
        "quant_signals_hit": quant_hits,
        "social_signals_covered": social_covered,
        "social_signals_total": 8,
        "social_signals_hit": social_hits,
        "complete_assessment": social_sufficient and quant["quant_checks_complete"],
        "false_safe_guard_triggered": (risk_score is None),
        "risk_score_scale": "0_to_100_higher_is_riskier",
    }

    sources = dict(result.get("field_sources") or {})
    meta = {
        "provider": "trap_signals_policy",
        "origin": "derived",
        "policy": POLICY,
        "quant_checks_complete": quant["quant_checks_complete"],
        "social_signals_covered": social_covered,
    }
    for key in ("trap_likelihood", "pump_dump_signals", "warning_flags"):
        sources[key] = meta
    if risk_score is not None:
        sources["risk_score"] = meta
    else:
        sources.pop("risk_score", None)

    return {**result, "data": data, "field_sources": sources}
