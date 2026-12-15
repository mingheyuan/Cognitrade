"""Daily prices, adjustments and point-in-time market overviews from TuShare."""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from datetime import date, timedelta
from math import isfinite
from time import monotonic
from typing import TYPE_CHECKING, Protocol, cast

from research_system.adapters.akshare.mapping import coerce_numeric, normalize_value
from research_system.adapters.tushare.client import create_tushare_client
from research_system.adapters.tushare.mapping import frame_records
from research_system.adapters.tushare.queries import (
    QUERY_ERRORS,
    Rows,
    record_query_failure,
)
from research_system.adapters.vendors.tushare_fundamental_adapter import (
    TuShareFundamentalAdapter,
)
from research_system.adapters.vendors.tushare_numeric_enrichment import enrich_basic
from research_system.common.timeutil import (
    parse_market_date_text,
    parse_numeric_date_key,
)

if TYPE_CHECKING:
    from pandas import DataFrame


class MarketClient(Protocol):
    def stock_basic(self, **params: object) -> DataFrame: ...
    def daily_basic(self, **params: object) -> DataFrame: ...
    def fina_indicator(self, **params: object) -> DataFrame: ...
    def index_member_all(self, **params: object) -> DataFrame: ...
    def namechange(self, **params: object) -> DataFrame: ...
    def adj_factor(self, **params: object) -> DataFrame: ...


@dataclass(frozen=True)
class MarketTables:
    basic: dict[str, object]
    valuation: dict[str, object]
    indicators: Rows
    name: object
    membership: dict[str, object]
    unavailable: list[str]


class TuShareMarketAdapter:
    vendor_name = "tushare"

    def __init__(
        self,
        token: str,
        *,
        endpoint: str | None = None,
        timeout: float = 15.0,
        source_id: str = "tushare",
    ) -> None:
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
    ) -> dict[str, object]:
        pro = create_tushare_client(
            self.token,
            endpoint=self.endpoint,
            timeout=self.timeout,
            source_id=self.source_id,
        )
        ts_code = self._ts_code(symbol)
        frame = pro.daily(ts_code=ts_code, start_date=start_date, end_date=end_date)
        if frame is None or frame.empty:
            raise ValueError(f"no market data returned for symbol {symbol}")
        frame = frame.copy()
        frame["trade_date"] = frame["trade_date"].map(self._compact_date)
        frame = frame.loc[
            frame["trade_date"].between(start_date, end_date)
        ].sort_values("trade_date")
        if frame.empty or frame["trade_date"].duplicated().any():
            raise ValueError("market dates empty or duplicated within query window")

        def _to_bars(df: DataFrame) -> list[dict[str, object]]:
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

        unadjusted_bars: list[dict[str, object]] | None = None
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
            **(
                {"unadjusted_bars": unadjusted_bars}
                if unadjusted_bars is not None
                else {}
            ),
            **(
                {"price_adjustment": dict(frame.attrs["price_adjustment"])}
                if "price_adjustment" in frame.attrs
                else {}
            ),
        }

    def get_market_overview(
        self,
        *,
        symbol: str,
        latest_bar: dict[str, object] | None = None,
        as_of_date: date | None = None,
    ) -> dict[str, object]:
        target = as_of_date or date.today()
        enrichment_deadline = monotonic() + 22
        ts_code = self._ts_code(symbol)
        pro = create_tushare_client(
            self.token,
            endpoint=self.endpoint,
            timeout=self.timeout,
            source_id=self.source_id,
        )
        tables = self._read_tables(pro, ts_code, target, as_of_date)
        seed = self._overview_seed(symbol, ts_code, tables, latest_bar, target)

        # The router imports this adapter during dimension selection.
        from research_system.adapters.vendors.tushare_dimension_router import (
            DimensionQueries,
        )

        q = DimensionQueries(pro, target)
        q.deadline = min(q.deadline, enrichment_deadline)
        enriched: dict[str, object] = enrich_basic(
            q, ts_code, as_of_date is not None, seed
        )
        if enriched.get("latest_price") is None and not any(
            coerce_numeric(tables.valuation.get(key)) is not None
            for key in ("total_mv", "total_share", "pe_ttm", "pb")
        ):
            raise ValueError(
                "no market data returned from price or valuation interfaces"
            )
        enriched["unavailable_interfaces"] = list(
            dict.fromkeys(tables.unavailable + [error["api"] for error in q.errors])
        )
        provenance = cast(
            dict[str, dict[str, object]] | None, enriched.get("_field_provenance")
        )
        for source, dest in (("change_pct", "pct_change"), ("turnover", "amount")):
            if enriched.get(dest) is None and enriched.get(source) is not None:
                enriched[dest] = enriched[source]
                if provenance is not None and source in provenance:
                    provenance[dest] = dict(provenance[source])
        return enriched

    def _read_tables(
        self, pro: MarketClient, ts_code: str, target: date, as_of_date: date | None
    ) -> MarketTables:
        cutoff = target.strftime("%Y%m%d")
        calls = {
            "basic": lambda: pro.stock_basic(
                ts_code=ts_code,
                fields="ts_code,symbol,name,fullname,enname,industry,list_date,act_name",
            ),
            "valuation": lambda: pro.daily_basic(
                ts_code=ts_code,
                start_date=(target - timedelta(days=60)).strftime("%Y%m%d"),
                end_date=cutoff,
                limit=100,
            ),
            "indicator": lambda: pro.fina_indicator(
                ts_code=ts_code,
                start_date=f"{target.year - 2}0101",
                end_date=cutoff,
                fields="ts_code,ann_date,end_date,eps,bps",
                limit=100,
            ),
            "industry": lambda: pro.index_member_all(ts_code=ts_code),
        }
        if as_of_date is not None:
            calls["names"] = lambda: pro.namechange(ts_code=ts_code)
        rows: dict[str, Rows] = {}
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
        visible = TuShareFundamentalAdapter._visible_rows(
            rows["valuation"], target, daily=True
        )
        profiles = TuShareFundamentalAdapter._basic_rows(rows["basic"], as_of_date)
        indicators = TuShareFundamentalAdapter._visible_rows(rows["indicator"], target)
        basic = profiles[0] if profiles else {}
        security_name = (
            basic.get("name")
            if as_of_date is None
            else self._historical_name(rows["names"], cutoff)
        )
        return MarketTables(
            basic=basic,
            valuation=visible[0] if visible else {},
            indicators=indicators,
            name=security_name,
            membership=self._membership(rows["industry"], ts_code, cutoff),
            unavailable=unavailable,
        )

    @staticmethod
    def _historical_name(rows: Rows, cutoff: str) -> object:
        eligible: list[tuple[str, object]] = []
        for row in rows:
            start = parse_numeric_date_key(row.get("start_date"))
            announced = parse_numeric_date_key(row.get("ann_date"))
            end = parse_numeric_date_key(row.get("end_date"))
            if (
                start
                and start <= cutoff
                and announced
                and announced <= cutoff
                and (not end or end >= cutoff)
            ):
                eligible.append((start, row.get("name")))
        return max(eligible, key=lambda pair: pair[0])[1] if eligible else None

    @staticmethod
    def _membership(rows: Rows, ts_code: str, cutoff: str) -> dict[str, object]:
        eligible: list[tuple[str, dict[str, object]]] = []
        for row in rows:
            if row.get("ts_code") != ts_code:
                continue
            start = parse_numeric_date_key(row.get("in_date"))
            end = parse_numeric_date_key(row.get("out_date"))
            if start and start <= cutoff and (not end or end > cutoff):
                eligible.append((start, row))
        return max(eligible, key=lambda pair: pair[0])[1] if eligible else {}

    def _overview_seed(
        self,
        symbol: str,
        ts_code: str,
        tables: MarketTables,
        latest_bar: dict[str, object] | None,
        target: date,
    ) -> dict[str, object]:
        basic, valuation = tables.basic, tables.valuation
        indicators, membership = tables.indicators, tables.membership
        cutoff = target.strftime("%Y%m%d")
        industry = (
            membership.get("l3_name")
            or membership.get("l2_name")
            or membership.get("l1_name")
            or basic.get("industry")
        )
        bar = latest_bar.copy() if latest_bar is not None else {}
        bar_date = self._compact_date(bar.get("date"))
        if bar_date and bar_date > cutoff:
            bar = {}
        latest_price = coerce_numeric(bar.get("close"))
        if latest_price is None:
            latest_price = coerce_numeric(valuation.get("close"))

        def scaled(key: str) -> float | None:
            value = coerce_numeric(valuation.get(key))
            return value * 10000 if value is not None else None

        overview: dict[str, object] = {
            "symbol": symbol,
            "normalized_symbol": ts_code,
            "security_name": tables.name,
            "full_name": basic.get("fullname"),
            "actual_controller": basic.get("act_name"),
            "listed_date": parse_market_date_text(basic.get("list_date"))
            if basic.get("list_date")
            else None,
            "industry": industry,
            "industry_membership": membership,
            "classification_version": "SW2021" if membership else None,
            "eps": coerce_numeric(indicators[0].get("eps")) if indicators else None,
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
            "valuation_date": parse_market_date_text(valuation.get("trade_date"))
            if valuation.get("trade_date")
            else None,
            "spot": bar,
            "valuation": valuation,
            "spot_found": bool(bar),
            "valuation_found": bool(valuation),
            "unavailable_interfaces": tables.unavailable,
        }
        seed = {
            **overview,
            "_tushare_daily_basic": valuation,
            "_tushare_stock_basic": basic,
            "_tushare_indicator_rows": indicators,
            "observed_at": parse_market_date_text(bar_date)
            if bar_date
            else overview["valuation_date"],
        }
        self._add_bar_values(seed, bar)
        return seed

    @staticmethod
    def _add_bar_values(seed: dict[str, object], bar: dict[str, object]) -> None:
        for source, field in (
            ("open", "open"),
            ("high", "high"),
            ("low", "low"),
            ("pre_close", "prev_close"),
            ("pct_change", "change_pct"),
            ("amount", "turnover"),
        ):
            value = coerce_numeric(bar.get(source))
            if value is not None:
                seed[field] = value

    @staticmethod
    def _compact_date(value: object) -> str:
        return parse_numeric_date_key(value)

    @staticmethod
    def _amount_yuan(value: object) -> float | None:
        # Tushare daily.amount is in thousands of CNY; host market bars and
        # overviews use CNY, like the other market-data providers.
        amount = coerce_numeric(value)
        return amount * 1000 if amount is not None else None

    @staticmethod
    def _apply_adjustment(
        pro: MarketClient,
        frame: DataFrame,
        ts_code: str,
        start_date: str,
        end_date: str,
        adjust: str,
    ) -> DataFrame:
        factors = pro.adj_factor(
            ts_code=ts_code, start_date=start_date, end_date=end_date
        )
        if factors is None or factors.empty:
            raise ValueError("adjustment factors unavailable")
        factors = factors[["trade_date", "adj_factor"]].copy()
        factors["trade_date"] = factors["trade_date"].map(
            TuShareMarketAdapter._compact_date
        )
        factors = factors.loc[factors["trade_date"].isin(frame["trade_date"])]
        merged = (
            frame.merge(factors, on="trade_date", how="left", validate="one_to_one")
            .sort_values("trade_date")
            .reset_index(drop=True)
        )
        numeric = merged["adj_factor"].map(coerce_numeric)
        if not numeric.map(
            lambda value: value is not None and isfinite(value) and value > 0
        ).all():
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
