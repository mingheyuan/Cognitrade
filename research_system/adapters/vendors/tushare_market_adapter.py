from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from datetime import date, timedelta
from math import isfinite
from time import monotonic
from typing import Any

from research_system.adapters.tushare.queries import QUERY_ERRORS, record_query_failure
from research_system.adapters.vendors.tushare_client import create_tushare_client
from research_system.adapters.vendors.tushare_fundamental_adapter import TuShareFundamentalAdapter
from research_system.adapters.vendors.tushare_numeric_enrichment import enrich_basic
from research_system.adapters.vendors.tushare_utils import frame_records

from research_system.adapters.vendors.akshare_utils import (
    coerce_numeric,
    normalize_value,
)

from research_system.common.timeutil import parse_market_date_text, parse_numeric_date_key


class TuShareMarketAdapter:
    vendor_name = "tushare"

    def __init__(self, token: str, *, endpoint: str | None = None, timeout: float = 15.0, source_id: str = "tushare") -> None:
        self.token = str(token or "").strip()
        self.endpoint = endpoint
        self.timeout = timeout
        self.source_id = source_id
        if not self.token:
            raise ValueError("tushare token is required")

    def get_market_snapshot(
        self,
        *,
        symbol: str,
        start_date: str,
        end_date: str,
        adjust: str = "",
    ) -> dict[str, Any]:
        pro = create_tushare_client(self.token, endpoint=self.endpoint, timeout=self.timeout, source_id=self.source_id)
        ts_code = self._ts_code(symbol)
        frame = pro.daily(ts_code=ts_code, start_date=start_date, end_date=end_date)
        if frame is None or frame.empty:
            raise ValueError(f"no market data returned for symbol {symbol}")
        frame = frame.copy()
        frame["trade_date"] = frame["trade_date"].map(self._compact_date)
        frame = frame.loc[frame["trade_date"].between(start_date, end_date)].sort_values("trade_date")
        if frame.empty or frame["trade_date"].duplicated().any():
            raise ValueError("market dates empty or duplicated within query window")
        def _to_bars(df) -> list[dict[str, Any]]:
            return [
                {
                    "date": parse_market_date_text(row.get("trade_date")),
                    "open": normalize_value(row.get("open")),
                    "high": normalize_value(row.get("high")),
                    "low": normalize_value(row.get("low")),
                    "close": normalize_value(row.get("close")),
                    "pre_close": normalize_value(row.get("pre_close")),
                    "volume": normalize_value(row.get("vol")),
                    "amount": self._amount_yuan(row.get("amount")),
                    "pct_change": normalize_value(row.get("pct_chg")),
                }
                for row in df.sort_values("trade_date").to_dict("records")
            ]

        unadjusted_bars: list[dict[str, Any]] | None = None
        if adjust in {"qfq", "hfq"}:
            unadjusted_bars = _to_bars(frame)
            frame = self._apply_adjustment(
                pro, frame, ts_code, start_date, end_date, adjust
            )
        bars = _to_bars(frame)
        return {
            "symbol": symbol,
            "normalized_symbol": ts_code,
            "start_date": start_date,
            "end_date": end_date,
            "adjust": adjust,
            "bars": bars,
            "latest_bar": dict(bars[-1]),
            "bar_count": len(bars),
            **({"unadjusted_bars": unadjusted_bars} if unadjusted_bars is not None else {}),
            **({"price_adjustment": dict(frame.attrs["price_adjustment"])}
               if "price_adjustment" in frame.attrs else {}),
        }

    def get_market_overview(
        self,
        *,
        symbol: str,
        latest_bar: dict[str, Any] | None = None,
        as_of_date: date | None = None,
    ) -> dict[str, Any]:
        target = as_of_date or date.today()
        enrichment_deadline = monotonic() + 22
        cutoff = target.strftime("%Y%m%d")
        ts_code = self._ts_code(symbol)
        pro = create_tushare_client(self.token, endpoint=self.endpoint, timeout=self.timeout, source_id=self.source_id)
        calls = {
            "basic": lambda: pro.stock_basic(ts_code=ts_code, fields="ts_code,symbol,name,fullname,enname,industry,list_date,act_name"),
            "valuation": lambda: pro.daily_basic(ts_code=ts_code, start_date=(target - timedelta(days=60)).strftime("%Y%m%d"), end_date=cutoff, limit=100),
            "indicator": lambda: pro.fina_indicator(ts_code=ts_code, start_date=f"{target.year - 2}0101", end_date=cutoff, fields="ts_code,ann_date,end_date,eps,bps", limit=100),
            "industry": lambda: pro.index_member_all(ts_code=ts_code),
        }
        if as_of_date is not None:
            calls["names"] = lambda: pro.namechange(ts_code=ts_code)
        rows: dict[str, list[dict[str, Any]]] = {}
        unavailable = []
        with ThreadPoolExecutor(max_workers=3) as pool:
            pending = {name: pool.submit(call) for name, call in calls.items()}
            for name, future in pending.items():
                try:
                    rows[name] = frame_records(future.result())
                except QUERY_ERRORS as exc:
                    record_query_failure(exc)
                    rows[name] = []
                    unavailable.append(name)
        visible = TuShareFundamentalAdapter._visible_rows(rows["valuation"], target, daily=True)
        valuation = (visible or [{}])[0]
        basic = (TuShareFundamentalAdapter._basic_rows(rows["basic"], as_of_date) or [{}])[0]
        indicators = TuShareFundamentalAdapter._visible_rows(rows["indicator"], target)
        name = basic.get("name")
        if as_of_date is not None:
            valid_names = [row for row in rows.get("names", []) if self._compact_date(row.get("start_date")) and self._compact_date(row["start_date"]) <= cutoff and self._compact_date(row.get("ann_date")) and self._compact_date(row["ann_date"]) <= cutoff and (not self._compact_date(row.get("end_date")) or self._compact_date(row["end_date"]) >= cutoff)]
            valid_names.sort(key=lambda row: self._compact_date(row.get("start_date")), reverse=True)
            name = (valid_names or [{}])[0].get("name")
        memberships = [row for row in rows["industry"] if str(row.get("ts_code") or "") == ts_code and self._compact_date(row.get("in_date")) and self._compact_date(row["in_date"]) <= cutoff and (not self._compact_date(row.get("out_date")) or self._compact_date(row["out_date"]) > cutoff)]
        memberships.sort(key=lambda row: self._compact_date(row.get("in_date")), reverse=True)
        membership = (memberships or [{}])[0]
        industry = membership.get("l3_name") or membership.get("l2_name") or membership.get("l1_name") or basic.get("industry")
        bar = dict(latest_bar or {})
        bar_date = self._compact_date(bar.get("date"))
        if bar_date and bar_date > cutoff:
            bar = {}
        latest_price = coerce_numeric(bar.get("close"))
        if latest_price is None:
            latest_price = coerce_numeric(valuation.get("close"))

        def scaled(key):
            value = coerce_numeric(valuation.get(key))
            return value * 10000 if value is not None else None

        overview = {
            "symbol": symbol,
            "normalized_symbol": ts_code,
            "security_name": name,
            "full_name": basic.get("fullname"),
            "actual_controller": basic.get("act_name"),
            "listed_date": parse_market_date_text(basic.get("list_date")) if basic.get("list_date") else None,
            "industry": industry,
            "industry_membership": membership,
            "classification_version": "SW2021" if membership else None,
            "eps": coerce_numeric((indicators or [{}])[0].get("eps")),
            "latest_price": latest_price,
            "pct_change": coerce_numeric(bar.get("pct_change")),
            "amount": coerce_numeric(bar.get("amount")),
            "market_cap": scaled("total_mv"),
            "float_market_cap": scaled("circ_mv"),
            "total_shares": scaled("total_share"),
            "float_shares": scaled("float_share"),
            "pe_ttm": coerce_numeric(valuation.get("pe_ttm")),
            "pe_static": coerce_numeric(valuation.get("pe")),
            "pb": coerce_numeric(valuation.get("pb")),
            "ps": coerce_numeric(valuation.get("ps_ttm")),
            "valuation_date": parse_market_date_text(valuation.get("trade_date")) if valuation.get("trade_date") else None,
            "spot": bar,
            "valuation": valuation,
            "spot_found": bool(bar),
            "valuation_found": bool(valuation),
            "unavailable_interfaces": unavailable,
        }
        # Reuse the same source-specific client and the remaining source
        # budget. Runtime import avoids the router/adapter import cycle.
        from research_system.adapters.vendors.tushare_dimension_router import (
            DimensionQueries,
        )

        q = DimensionQueries(pro, target)
        q.deadline = min(q.deadline, enrichment_deadline)
        seed = {**overview, "_tushare_daily_basic": valuation, "_tushare_stock_basic": basic, "_tushare_indicator_rows": indicators,
                "observed_at": parse_market_date_text(bar_date) if bar_date else overview["valuation_date"]}
        for source, field in (("open", "open"), ("high", "high"), ("low", "low"), ("pre_close", "prev_close"),
                              ("pct_change", "change_pct"), ("amount", "turnover")):
            value = coerce_numeric(bar.get(source))
            if value is not None:
                seed[field] = value
        enriched = enrich_basic(q, ts_code, as_of_date is not None, seed)
        if enriched.get("latest_price") is None and not any(coerce_numeric(valuation.get(key)) is not None for key in ("total_mv", "total_share", "pe_ttm", "pb")):
            raise ValueError("no market data returned from price or valuation interfaces")
        enriched["unavailable_interfaces"] = list(dict.fromkeys(unavailable + [error["api"] for error in q.errors]))
        provenance = enriched.get("_field_provenance", {})
        for source, dest in (("change_pct", "pct_change"), ("turnover", "amount")):
            if enriched.get(dest) is None and enriched.get(source) is not None:
                enriched[dest] = enriched[source]
                if source in provenance:
                    provenance[dest] = dict(provenance[source])
        return enriched

    @staticmethod
    def _compact_date(value: Any) -> str:
        return parse_numeric_date_key(value)

    @staticmethod
    def _amount_yuan(value: Any) -> float | None:
        # Tushare daily.amount is in thousands of CNY; host market bars and
        # overviews use CNY, like the other market-data providers.
        amount = coerce_numeric(value)
        return amount * 1000 if amount is not None else None

    @staticmethod
    def _apply_adjustment(
        pro, frame, ts_code: str, start_date: str, end_date: str, adjust: str
    ):
        factors = pro.adj_factor(
            ts_code=ts_code, start_date=start_date, end_date=end_date
        )
        if factors is None or factors.empty:
            raise ValueError("adjustment factors unavailable")
        factors = factors[["trade_date", "adj_factor"]].copy()
        factors["trade_date"] = factors["trade_date"].map(TuShareMarketAdapter._compact_date)
        factors = factors.loc[factors["trade_date"].isin(frame["trade_date"])]
        merged = frame.merge(
            factors, on="trade_date", how="left", validate="one_to_one"
        ).sort_values("trade_date").reset_index(drop=True)
        numeric = merged["adj_factor"].map(coerce_numeric)
        if not numeric.map(lambda value: value is not None and isfinite(value) and value > 0).all():
            raise ValueError("adjustment factors incomplete or invalid")
        anchor_row = merged.iloc[-1 if adjust == "qfq" else 0]
        anchor = float(numeric.iloc[-1 if adjust == "qfq" else 0])
        ratio = numeric / anchor
        for column in ("open", "high", "low", "close", "pre_close"):
            if column in merged:
                merged[column] = merged[column] * ratio
        merged.attrs["price_adjustment"] = {
            "type": adjust,
            "anchor_date": parse_market_date_text(anchor_row["trade_date"]),
            "anchor_factor": anchor,
            "factor_count": len(merged),
            "source_interface": "daily+adj_factor",
            "method": "price * adj_factor / anchor_factor",
        }
        return merged

    @staticmethod
    def _ts_code(symbol: str) -> str:
        raw = str(symbol or "").strip().upper()
        if "." in raw:
            code, suffix = raw.split(".", 1)
            if suffix in {"SH", "SZ", "BJ"}:
                return f"{code[-6:]}.{suffix}"
        code = "".join(char for char in raw if char.isdigit())[-6:]
        suffix = (
            "BJ"
            if code.startswith(("4", "8", "920"))
            else "SH"
            if code.startswith(("5", "6", "9"))
            else "SZ"
        )
        return f"{code}.{suffix}"
