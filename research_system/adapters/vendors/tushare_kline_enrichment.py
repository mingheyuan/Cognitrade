"""TuShare chip-model observations mapped to UZI's chip presentation units."""
from datetime import datetime, time, timedelta
from zoneinfo import ZoneInfo

from research_system.common.numbers import scaled_float, to_float
from research_system.common.timeutil import parse_date_prefix_iso


def enrich_kline(q, ticker, data):
    from .tushare_dimension_router import compact_date, select_visible_rows
    rows = q.rows("cyq_perf", ts_code=ticker, start_date=(q.target - timedelta(days=60)).strftime("%Y%m%d"),
                  end_date=q.target.strftime("%Y%m%d"), optional=True)
    start = (q.target - timedelta(days=60)).strftime("%Y%m%d")
    rows = [r for r in select_visible_rows(rows, q.target, "trade_date")
            if compact_date(r["trade_date"]) >= start
            and any(to_float(r.get(field)) is not None for field in ("winner_rate", "cost_50pct", "cost_15pct", "cost_85pct", "cost_5pct", "cost_95pct"))]
    if getattr(q, "cutoff_at", None):
        cutoff = datetime.fromisoformat(str(q.cutoff_at).replace("Z", "+00:00"))
        cutoff = cutoff if cutoff.tzinfo else cutoff.replace(tzinfo=ZoneInfo("Asia/Shanghai"))
        rows = [r for r in rows if datetime.combine(datetime.strptime(compact_date(r["trade_date"]), "%Y%m%d").date(),
                    time(19), ZoneInfo("Asia/Shanghai")) <= cutoff]
    rows = sorted(rows, key=lambda r: compact_date(r["trade_date"]))[-30:]
    if not rows:
        return data
    history = []
    for row in rows:
        point = {"日期": parse_date_prefix_iso(row["trade_date"])}
        for key, field, scale in (("获利比例", "winner_rate", .01), ("平均成本", "cost_50pct", 1),
                                 ("70成本-低", "cost_15pct", 1), ("70成本-高", "cost_85pct", 1),
                                 ("90成本-低", "cost_5pct", 1), ("90成本-高", "cost_95pct", 1)):
            point[key] = scaled_float(row.get(field), scale)
        for percent in (70, 90):
            low, high = point[f"{percent}成本-低"], point[f"{percent}成本-高"]
            if low is not None and high is not None and 0 <= low <= high and high + low > 0:
                # The AkShare function used by native UZI defines concentration
                # as (upper-lower)/(upper+lower), and avgCost as the median.
                point[f"{percent}集中度"] = (high - low) / (high + low)
        history.append(point)
    last = history[-1]
    chip = {"profit_ratio": last["获利比例"], "avg_cost": last["平均成本"],
            "cost_low_70": last["70成本-低"], "cost_high_70": last["70成本-高"],
            "concentration_70": last.get("70集中度"), "concentration_90": last.get("90集中度"),
            "history_30d": history,
            "model_basis": "tushare_community_chip_model; UZI median-cost/concentration units",
            "observed_date": last["日期"], "weighted_average_cost": to_float(rows[-1].get("weight_avg"))}
    data = {**data, "chip_distribution": chip}
    provenance = dict(data.get("_field_provenance") or {})
    for field in chip:
        provenance[f"chip_distribution.{field}"] = {
            "origin": "derived" if field in {"profit_ratio", "concentration_70", "concentration_90", "history_30d"} else "direct",
            "source_interface": "cyq_perf", "source_fields": ["cyq_perf.winner_rate", "cyq_perf.cost_5pct", "cyq_perf.cost_15pct", "cyq_perf.cost_50pct", "cyq_perf.cost_85pct", "cyq_perf.cost_95pct"],
            "method": "winner_rate/100; median cost; (upper-lower)/(upper+lower)",
        }
    data["_field_provenance"] = provenance
    return data
