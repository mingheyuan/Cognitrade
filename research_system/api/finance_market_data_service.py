from __future__ import annotations

import time
from collections.abc import Iterable
from datetime import UTC, date, datetime
from pathlib import Path
from threading import RLock
from typing import TYPE_CHECKING, Any

from sqlalchemy.exc import SQLAlchemyError

from research_system.common import first_float
from research_system.market_data import MarketDataServiceError
from research_system.runtime import SnapshotCollector, finance, record_runtime_failure

if TYPE_CHECKING:
    from research_system.runtime import FundMaster as FundSecurityMaster
    from research_system.runtime import SecurityMaster as AShareSecurityMaster
else:
    FundSecurityMaster = finance.fund_master
    AShareSecurityMaster = finance.security_master

_EXCHANGE_FUND_PREFIXES = ("50", "51", "52", "56", "58", "15", "16")
_STOCK_ONLY_PREFIXES = ("60", "68", "30", "002", "003", "43", "83", "87", "92")
_LIVE_QUOTE_TTL_SECONDS = 15.0
_OTC_NAV_TTL_SECONDS = 60.0


collect_snapshots = finance.collect_snapshots
_MARKET_DATA_SNAPSHOT_TYPES = (
    "market",
    "kline",
    "fundamental",
    "capital_flow",
    "sentiment",
    "notice",
    "events",
    "lhb",
)


class FinanceMarketDataError(ValueError):
    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.message = message


class FinanceMarketDataService:
    """Read-only Finance Pack facade used by the workspace and paper ledger."""

    def __init__(
        self,
        *,
        cache_root: Path,
        collector: SnapshotCollector = collect_snapshots,
        security_master: AShareSecurityMaster | None = None,
        fund_master: FundSecurityMaster | None = None,
    ) -> None:
        self.cache_root = Path(cache_root)
        self.collector = collector
        self.security_master = security_master or AShareSecurityMaster()
        self.fund_master = fund_master or FundSecurityMaster()
        self._market_data_center = None
        self._lock = RLock()
        self._live_quote_cache: dict[tuple[str, str], tuple[float, dict[str, Any]]] = {}
        self._etf_spot_cache: tuple[float, list[dict[str, Any]]] | None = None

    def bind_market_data_center(self, service) -> None:
        """Bind the DB-only workspace projection after the shared DB starts."""

        self._market_data_center = service

    def search_securities(self, query: str, *, limit: int = 8) -> list[dict[str, Any]]:
        normalized_query = str(query or "").strip()
        if not normalized_query:
            return []
        normalized_limit = min(max(int(limit), 1), 20)
        db_only = self._market_data_center is not None
        resolution = self.security_master.resolve(
            normalized_query,
            # Once the database-first center is bound, a GET may use only
            # deterministic aliases/codes plus already-published Bundles.
            allow_network=not db_only,
        )
        rows_by_symbol = {} if db_only else self._security_rows_by_symbol()
        results: list[dict[str, Any]] = []
        for symbol in resolution.symbols:
            row = (
                self._workspace_security_row(symbol)
                if db_only
                else rows_by_symbol.get(symbol, {})
            )
            results.append(
                {
                    "symbol": symbol,
                    "name": str(row.get("name") or self._name_from_matches(resolution.matches, symbol) or symbol),
                    "latest_price": row.get("latest_price"),
                    "pct_change": row.get("pct_change"),
                    "source": str(row.get("source") or resolution.source),
                }
            )
        if not results:
            folded = normalized_query.casefold()
            for row in rows_by_symbol.values():
                if folded in str(row.get("symbol") or "").casefold() or folded in str(row.get("name") or "").casefold():
                    results.append(self._public_security_row(row))
                    if len(results) >= normalized_limit:
                        break
        return results[:normalized_limit]

    def get_market_data(
        self,
        query: str,
        *,
        refresh: bool = False,
        as_of_date: date | None = None,
    ) -> dict[str, Any]:
        if self._market_data_center is not None:
            # ``refresh`` is intentionally ignored in DB mode. A GET must never
            # turn into acquisition; callers use POST collection-jobs instead.
            symbol, _ = self.resolve_security(query, allow_network=False)
            payload = self._workspace_market_data(symbol, as_of_date=as_of_date)
            payload["refresh_requested"] = bool(refresh)
            payload["refresh_performed"] = False
            return payload
        symbol, name = self.resolve_security(query)
        snapshots = self._collect(
            query=f"{name}（{symbol}）行情与基本面数据",
            symbol=symbol,
            snapshot_types=_MARKET_DATA_SNAPSHOT_TYPES,
            refresh=refresh,
        )
        by_type = {
            str(snapshot.get("snapshot_type") or ""): snapshot
            for snapshot in snapshots
            if isinstance(snapshot, dict)
        }
        market = self._facts(by_type.get("market"))
        kline = self._facts(by_type.get("kline"))
        quality = {
            snapshot_type: self._quality(by_type.get(snapshot_type))
            for snapshot_type in _MARKET_DATA_SNAPSHOT_TYPES
        }
        sources = {
            snapshot_type: self._source(by_type.get(snapshot_type))
            for snapshot_type in _MARKET_DATA_SNAPSHOT_TYPES
        }
        return {
            "symbol": symbol,
            "name": name,
            "retrieved_at": datetime.now(UTC).isoformat(),
            "quality_status": self._overall_quality(quality.values()),
            "quality": quality,
            "sources": sources,
            "sections": {
                "market": {
                    "overview": dict(market.get("market_overview") or {}),
                    "history_summary": dict(market.get("market_hist") or {}),
                },
                "kline": dict(kline.get("history") or market.get("market_hist") or {}),
                "fundamental": self._facts(by_type.get("fundamental")),
                "capital_flow": self._facts(by_type.get("capital_flow")),
                "sentiment": self._facts(by_type.get("sentiment")),
                "notices": self._facts(by_type.get("notice")),
                "events": self._facts(by_type.get("events")),
                "lhb": self._facts(by_type.get("lhb")),
            },
        }

    def get_quote(self, query: str, *, refresh: bool = False) -> dict[str, Any]:
        """Return a public, side-effect-free quote projection.

        In production the market-data center is bound during application
        startup, so this method reads only the latest published Bundle.  The
        legacy collector remains available through :meth:`get_live_quote` for
        explicit execution workflows, never as a GET fallback.
        """

        if self._market_data_center is not None:
            workspace = self.get_market_data(query, refresh=refresh)
            return self._quote_from_workspace(workspace)
        return self.get_live_quote(query, refresh=refresh)

    def infer_asset_type(self, symbol: str, asset_type: str | None = None) -> str:
        """Infer normalized paper-trading asset type (`stock`, `exchange_fund`, `otc_fund`)."""

        if asset_type is not None:
            normalized_type = str(asset_type).strip().lower()
            if normalized_type not in {"stock", "exchange_fund", "otc_fund"}:
                raise FinanceMarketDataError(
                    "invalid_asset_type",
                    "asset_type 仅支持 stock、exchange_fund 或 otc_fund",
                )
            return normalized_type
        raw = str(symbol or "").strip().upper()
        has_exchange_suffix = raw.endswith((".SH", ".SZ", ".BJ"))
        bare = raw.split(".")[0].strip()
        if bare.startswith(_EXCHANGE_FUND_PREFIXES) and len(bare) == 6 and bare.isdigit():
            return "exchange_fund"
        if has_exchange_suffix:
            return "stock"
        if len(bare) == 6 and bare.isdigit():
            if bare.startswith(_STOCK_ONLY_PREFIXES):
                return "stock"
            # Codes like 020464 or 005827 without an exchange suffix: check stock aliases first, then OTC fund catalog.
            stock_res = self.security_master.resolve(bare, allow_network=False)
            # External resolvers can support symbol resolution without an alias table.
            aliases = (
                self.security_master.aliases
                if type(self.security_master) is AShareSecurityMaster
                else getattr(self.security_master, "aliases", {})
            )
            if bare in aliases.values() or (
                stock_res.matches and any(m.get("source") != "query_code" for m in stock_res.matches)
            ):
                return "stock"
            if self._looks_like_otc_fund_code(bare):
                return "otc_fund"
        return "stock"

    def _looks_like_otc_fund_code(self, code: str) -> bool:
        if not (len(code) == 6 and code.isdigit()):
            return False
        if self._market_data_center is not None:
            try:
                workspace = self._workspace_market_data(code)
            except FinanceMarketDataError as exc:
                # The catalogue can identify funds without a published Bundle.
                record_runtime_failure("quotes.classify_bundle", exc)
            else:
                if str(workspace.get("asset_family")).lower() == "fund":
                    return True
        res = self.fund_master.resolve(code, supplied_codes=(code,), allow_network=True)
        for match in res.matches:
            if match.get("fund_code") == code:
                ftype = str(match.get("fund_type")).upper()
                if "ETF联接" in ftype or "ETF FEEDER" in ftype or (
                    "ETF" not in ftype and "LOF" not in ftype
                ):
                    return True
        # Standard A-share stocks without suffix usually start with 000/001/002/003/60/68/30; 01x/02x/004-009/01x+ are OTC funds.
        return not code.startswith(("000", "001", "002", "003", "600", "601", "603", "605", "688", "689", "300", "301", "430", "83", "87", "92"))

    def get_live_fund_nav(self, fund_code: str, *, refresh: bool = True) -> dict[str, Any]:
        """Fetch latest unit NAV for an OTC public fund (with short TTL cache & bundle fallback)."""

        code = str(fund_code or "").strip().split(".")[0].strip()
        if not (len(code) == 6 and code.isdigit()):
            raise FinanceMarketDataError("security_not_found", f"未识别到有效场外基金代码：{fund_code}")
        cache_key = ("otc_fund", code)
        now_mono = time.monotonic()
        with self._lock:
            cached = self._live_quote_cache.get(cache_key)
            if cached is not None and (not refresh or (now_mono - cached[0]) < _OTC_NAV_TTL_SECONDS):
                return dict(cached[1])

        name = code
        res = self.fund_master.resolve(code, supplied_codes=(code,), allow_network=refresh)
        for match in res.matches:
            if match.get("fund_code") == code and match.get("fund_name"):
                name = str(match["fund_name"])
                break

        if refresh:
            try:
                import akshare as ak

                df = ak.fund_open_fund_info_em(symbol=code, indicator="单位净值走势")
            except Exception as exc:  # noqa: BLE001 - AKShare NAV failures must leave a previously cached NAV usable.
                record_runtime_failure("quotes.fund_nav", exc)
            else:
                if df is not None and not df.empty:
                    last = df.iloc[-1].to_dict()
                    unit_nav = first_float(last.get("单位净值"), last.get("unit_nav"), last.get("nav"))
                    pct_change = first_float(last.get("日增长率"), last.get("pct_change"))
                    nav_date = last.get("净值日期") or last.get("date")
                    if hasattr(nav_date, "isoformat"):
                        nav_date = nav_date.isoformat()
                    if unit_nav is not None and unit_nav > 0:
                        payload = {
                            "symbol": code,
                            "name": name,
                            "asset_type": "otc_fund",
                            "latest_price": float(unit_nav),
                            "unit_nav": float(unit_nav),
                            "bid_price_1": float(unit_nav),
                            "ask_price_1": float(unit_nav),
                            "pct_change": pct_change,
                            "as_of": str(nav_date or datetime.now(UTC).date().isoformat()),
                            "source": {"provider_id": "akshare_fund_open_fund_info_em"},
                            "quality_status": "available",
                            "purchase_open": True,
                            "redemption_open": True,
                        }
                        with self._lock:
                            self._live_quote_cache[cache_key] = (time.monotonic(), dict(payload))
                        return payload

        # Fall back to workspace bundle if fund NAV was captured there, or stale cache.
        with self._lock:
            cached = self._live_quote_cache.get(cache_key)
            if cached is not None:
                return dict(cached[1])
        raise FinanceMarketDataError(
            "quote_unavailable",
            f"场外基金 {name}（{code}）暂未获取到有效单位净值",
        )

    def _get_live_exchange_fund_quote(self, query: str, *, refresh: bool = True) -> dict[str, Any]:
        raw = str(query or "").strip().upper()
        bare = raw.split(".")[0].strip()
        if not (len(bare) == 6 and bare.isdigit()):
            raise FinanceMarketDataError("security_not_found", f"未识别到有效场内基金代码：{query}")
        exchange = "SH" if bare.startswith(("5", "6", "9")) else "SZ"
        canonical = f"{bare}.{exchange}"
        cache_key = ("exchange_fund", canonical)
        now_mono = time.monotonic()
        with self._lock:
            cached = self._live_quote_cache.get(cache_key)
            if cached is not None and (not refresh or (now_mono - cached[0]) < _LIVE_QUOTE_TTL_SECONDS):
                return dict(cached[1])

        if refresh:
            rows = self._cached_etf_spot_rows()
            sina_code = f"{exchange.lower()}{bare}"
            match = next(
                (
                    r for r in rows
                    if str(r.get("代码")).lower() in {sina_code, bare}
                ),
                None,
            )
            if match is not None:
                price = first_float(match.get("最新价"), match.get("今开"), match.get("昨收"))
                if price is not None and price > 0:
                    payload = {
                        "symbol": canonical,
                        "name": str(match.get("名称") or canonical),
                        "asset_type": "exchange_fund",
                        "latest_price": float(price),
                        "bid_price_1": first_float(match.get("买入")),
                        "ask_price_1": first_float(match.get("卖出")),
                        "pct_change": first_float(match.get("涨跌幅")),
                        "as_of": datetime.now(UTC).isoformat(),
                        "source": {"provider_id": "akshare_fund_etf_category_sina"},
                        "quality_status": "available",
                    }
                    with self._lock:
                        self._live_quote_cache[cache_key] = (time.monotonic(), dict(payload))
                    return payload
            try:
                import akshare as ak

                df = ak.fund_etf_hist_em(symbol=bare, period="daily", adjust="")
            except Exception as exc:  # noqa: BLE001 - AKShare history is the final external source before cached ETF prices.
                record_runtime_failure("quotes.etf_history", exc)
            else:
                if df is not None and not df.empty:
                    last = df.iloc[-1].to_dict()
                    price = first_float(last.get("收盘"), last.get("close"))
                    if price is not None and price > 0:
                        payload = {
                            "symbol": canonical,
                            "name": canonical,
                            "asset_type": "exchange_fund",
                            "latest_price": float(price),
                            "bid_price_1": None,
                            "ask_price_1": None,
                            "pct_change": first_float(last.get("涨跌幅")),
                            "as_of": str(last.get("日期") or datetime.now(UTC).date().isoformat()),
                            "source": {"provider_id": "akshare_fund_etf_hist_em"},
                            "quality_status": "available",
                        }
                        with self._lock:
                            self._live_quote_cache[cache_key] = (time.monotonic(), dict(payload))
                        return payload

        with self._lock:
            cached = self._live_quote_cache.get(cache_key)
            if cached is not None:
                return dict(cached[1])
        raise FinanceMarketDataError(
            "quote_unavailable",
            f"场内基金 {canonical} 当前没有可用于模拟成交的行情价格",
        )

    def _cached_etf_spot_rows(self) -> list[dict[str, Any]]:
        now_mono = time.monotonic()
        with self._lock:
            if self._etf_spot_cache is not None and (now_mono - self._etf_spot_cache[0]) < _LIVE_QUOTE_TTL_SECONDS:
                return self._etf_spot_cache[1]
        import akshare as ak

        rows: list[dict[str, Any]] = []
        for cat in ("ETF基金", "LOF基金"):
            try:
                df = ak.fund_etf_category_sina(symbol=cat)
            except Exception as exc:  # noqa: BLE001 - ETF and LOF quotes are independent external requests.
                record_runtime_failure("quotes.etf_category", exc)
            else:
                if df is not None and not df.empty:
                    rows.extend(df.to_dict(orient="records"))
        if rows:
            with self._lock:
                self._etf_spot_cache = (time.monotonic(), rows)
        return rows

    def get_realtime_quote(
        self,
        symbol: str,
        *,
        asset_type: str | None = None,
        refresh: bool = True,
    ) -> dict[str, Any]:
        """Fetch live quote with short TTL cache for real-time P&L valuation, falling back safely."""

        resolved = self.infer_asset_type(symbol, asset_type=asset_type)
        if refresh:
            try:
                return self.get_live_quote(symbol, refresh=True, asset_type=resolved)
            except (FinanceMarketDataError, OSError) as exc:
                if resolved == "otc_fund":
                    raise
                # Stocks and listed funds can be valued from a published quote.
                record_runtime_failure("quotes.refresh", exc)
        if resolved == "otc_fund":
            return self.get_live_fund_nav(symbol, refresh=False)
        return self.get_quote(symbol, refresh=False)

    def get_live_quote(
        self,
        query: str,
        *,
        refresh: bool = True,
        asset_type: str | None = None,
    ) -> dict[str, Any]:
        """Acquire a quote for an explicit server-side execution workflow."""

        resolved_type = self.infer_asset_type(query, asset_type=asset_type)
        if resolved_type == "otc_fund":
            return self.get_live_fund_nav(query, refresh=refresh)
        if resolved_type == "exchange_fund":
            return self._get_live_exchange_fund_quote(query, refresh=refresh)

        bare_query = str(query or "").strip().upper()
        cache_key = ("stock", bare_query)
        now_mono = time.monotonic()
        with self._lock:
            cached = self._live_quote_cache.get(cache_key)
            if cached is not None and (not refresh or (now_mono - cached[0]) < _LIVE_QUOTE_TTL_SECONDS):
                return dict(cached[1])

        symbol, name = self.resolve_security(query)
        snapshot = self._collect(
            query=f"{name}（{symbol}）最新行情",
            symbol=symbol,
            snapshot_types=("market",),
            refresh=refresh,
        )
        market_snapshot = next(
            (item for item in snapshot if str(item.get("snapshot_type") or "") == "market"),
            {},
        )
        facts = self._facts(market_snapshot)
        overview = dict(facts.get("market_overview") or {})
        history = dict(facts.get("market_hist") or {})
        latest_bar = dict(history.get("latest_bar") or {})
        price = first_float(overview.get("latest_price"), latest_bar.get("close"))
        if price is None or price <= 0:
            raise FinanceMarketDataError(
                "quote_unavailable",
                f"{name}（{symbol}）当前没有可用于模拟成交的行情价格",
            )
        payload = {
            "symbol": symbol,
            "name": name,
            "asset_type": "stock",
            "latest_price": price,
            "bid_price_1": first_float(
                overview.get("bid_price_1"),
                overview.get("bid1"),
                overview.get("买一"),
            ),
            "ask_price_1": first_float(
                overview.get("ask_price_1"),
                overview.get("ask1"),
                overview.get("卖一"),
            ),
            "pct_change": first_float(overview.get("pct_change")),
            "as_of": latest_bar.get("date") or overview.get("valuation_date") or market_snapshot.get("snapshot_date"),
            "source": self._source(market_snapshot),
            "quality_status": self._quality(market_snapshot),
        }
        with self._lock:
            self._live_quote_cache[cache_key] = (time.monotonic(), dict(payload))
            self._live_quote_cache[("stock", str(symbol).upper())] = (time.monotonic(), dict(payload))
        return payload

    def resolve_security(self, query: str, *, allow_network: bool = True) -> tuple[str, str]:
        normalized = str(query or "").strip()
        if not normalized:
            raise FinanceMarketDataError("security_required", "请输入股票代码或名称")
        resolution = self.security_master.resolve(normalized, allow_network=allow_network)
        if resolution.ambiguous_terms:
            raise FinanceMarketDataError(
                "security_ambiguous",
                f"股票名称存在歧义：{', '.join(resolution.ambiguous_terms)}，请改用六位股票代码",
            )
        if not resolution.symbols:
            raise FinanceMarketDataError("security_not_found", "未识别到 A 股股票代码或名称")
        if len(resolution.symbols) > 1:
            raise FinanceMarketDataError("security_ambiguous", "识别到多只股票，请一次只输入一只")
        symbol = resolution.symbols[0]
        # ``rows()`` may refresh the provider-backed security master.  Offline
        # Bundle reads must therefore use only matches returned by the
        # deterministic alias/code resolver.
        row = self._security_rows_by_symbol().get(symbol, {}) if allow_network else {}
        name = str(row.get("name") or self._name_from_matches(resolution.matches, symbol) or symbol)
        return symbol, name

    def _workspace_market_data(
        self,
        symbol: str,
        *,
        as_of_date: date | None = None,
    ) -> dict[str, Any]:
        last_error: MarketDataServiceError | None = None
        for candidate in self._database_symbol_candidates(symbol):
            try:
                return dict(
                    self._market_data_center.get_workspace_market_data(
                        symbol=candidate,
                        # Interactive reads use the exchange-local current day;
                        # historical consumers must bind the exact replay cutoff.
                        as_of_date=as_of_date,
                    )
                )
            except MarketDataServiceError as exc:
                if exc.code != "published_bundle_missing":
                    raise FinanceMarketDataError(exc.code, exc.message) from exc
                # A bare code may be published under its exchange-qualified symbol.
                last_error = exc
            except (OSError, SQLAlchemyError) as exc:
                raise FinanceMarketDataError(
                    "market_data_bundle_unavailable", "数据库中没有可读取的完整行情 Bundle"
                ) from exc
        assert last_error is not None
        raise FinanceMarketDataError(last_error.code, last_error.message) from last_error

    @staticmethod
    def _database_symbol_candidates(symbol: str) -> tuple[str, ...]:
        normalized = str(symbol or "").strip().upper()
        candidates = [normalized]
        if len(normalized) == 6 and normalized.isdigit():
            if normalized.startswith(("4", "8")):
                suffix = "BJ"
            elif normalized.startswith(("5", "6", "9")):
                suffix = "SH"
            else:
                suffix = "SZ"
            candidates.append(f"{normalized}.{suffix}")
        return tuple(dict.fromkeys(candidates))

    def _workspace_security_row(self, symbol: str) -> dict[str, Any]:
        """Best-effort DB enrichment for offline security search."""

        try:
            workspace = self._workspace_market_data(symbol)
            quote = self._quote_from_workspace(workspace)
        except FinanceMarketDataError as exc:
            # Search still returns the resolved security without an optional Bundle quote.
            record_runtime_failure("quotes.search_bundle", exc)
            return {}
        return {
            "symbol": quote["symbol"],
            "name": quote["name"],
            "latest_price": quote["latest_price"],
            "pct_change": quote.get("pct_change"),
            "source": "market_data_bundle",
        }

    def _quote_from_workspace(self, workspace: dict[str, Any]) -> dict[str, Any]:
        sections = dict(workspace.get("sections") or {})
        market = dict(sections.get("market") or {})
        overview = dict(
            market.get("market_overview")
            or market.get("overview")
            or market
        )
        kline = dict(sections.get("kline") or {})
        history = dict(
            market.get("market_hist")
            or kline.get("history")
            or kline
        )
        bars = history.get("ohlcv") or history.get("bars") or []
        latest_bar = dict(history.get("latest_bar") or {})
        if not latest_bar and isinstance(bars, list) and bars and isinstance(bars[-1], dict):
            latest_bar = dict(bars[-1])
        price = first_float(
            overview.get("latest_price"),
            overview.get("price"),
            latest_bar.get("close"),
        )
        symbol = str(workspace.get("symbol") or overview.get("symbol") or "")
        name = str(workspace.get("name") or overview.get("name") or symbol)
        if price is None or price <= 0:
            raise FinanceMarketDataError(
                "quote_unavailable",
                f"{name}（{symbol}）的已发布 Bundle 没有有效行情价格",
            )
        source = {
            "mode": "bundle_only",
            "bundle_id": workspace.get("bundle_id"),
            "manifest_hash": workspace.get("bundle_manifest_hash"),
        }
        return {
            "symbol": symbol,
            "name": name,
            "latest_price": price,
            "bid_price_1": first_float(
                overview.get("bid_price_1"),
                overview.get("bid1"),
                overview.get("买一"),
            ),
            "ask_price_1": first_float(
                overview.get("ask_price_1"),
                overview.get("ask1"),
                overview.get("卖一"),
            ),
            "pct_change": first_float(overview.get("pct_change")),
            "as_of": (
                overview.get("observed_at")
                or latest_bar.get("date")
                or workspace.get("cutoff_at")
                or workspace.get("as_of_date")
            ),
            "source": source,
            "quality_status": str(workspace.get("quality_status") or "available"),
            "refresh_requested": bool(workspace.get("refresh_requested")),
            "refresh_performed": False,
        }

    def _collect(
        self,
        *,
        query: str,
        symbol: str,
        snapshot_types: Iterable[str],
        refresh: bool,
    ) -> list[dict[str, Any]]:
        # The Pack cache writer is synchronous and file-backed. Serialising only
        # this very small facade prevents two refreshes from replacing one cache
        # partition at the same time while snapshot providers still run in parallel.
        with self._lock:
            return self.collector(
                query=query,
                symbols=[symbol],
                snapshot_types=snapshot_types,
                cache_root=None if refresh else self.cache_root,
                research_profile="workspace_market_data",
                # Several AkShare endpoints initialise the embedded JavaScript
                # runtime lazily. Initialising those providers in parallel can
                # abort the whole process on macOS, so this public workspace
                # facade deliberately serialises provider calls. Pack caches
                # keep subsequent reads fast.
                max_workers=1,
            )

    def _security_rows_by_symbol(self) -> dict[str, dict[str, Any]]:
        return {
            str(row["symbol"]): dict(row)
            for row in self.security_master.rows()
            if row.get("symbol")
        }

    @staticmethod
    def _facts(snapshot: dict[str, Any] | None) -> dict[str, Any]:
        facts = (snapshot or {}).get("facts")
        return dict(facts) if isinstance(facts, dict) else {}

    @staticmethod
    def _quality(snapshot: dict[str, Any] | None) -> str:
        payload = snapshot or {}
        facts = FinanceMarketDataService._facts(payload)
        declared = str(
            payload.get("quality_status")
            or payload.get("status")
            or facts.get("availability")
            or ""
        ).strip().lower()
        if declared in {
            "data_gap",
            "degraded",
            "assumption_only",
            "no_data",
            "provider_unavailable",
            "rate_limited",
            "parse_failed",
        }:
            return declared
        return "degraded" if payload.get("degraded") else "available"

    @staticmethod
    def _overall_quality(values: Iterable[str]) -> str:
        states = set(values)
        if states == {"available"}:
            return "available"
        if "available" in states:
            return "partial"
        return "degraded"

    @staticmethod
    def _source(snapshot: dict[str, Any] | None) -> dict[str, Any]:
        payload = snapshot or {}
        source = payload.get("primary_source") or payload.get("source") or {}
        return dict(source) if isinstance(source, dict) else {}

    @staticmethod
    def _name_from_matches(matches: Iterable[dict[str, Any]], symbol: str) -> str:
        for match in matches:
            if str(match.get("symbol") or "") == symbol and match.get("name"):
                return str(match["name"])
        return ""

    @staticmethod
    def _public_security_row(row: dict[str, Any]) -> dict[str, Any]:
        return {
            "symbol": row.get("symbol"),
            "name": row.get("name"),
            "latest_price": row.get("latest_price"),
            "pct_change": row.get("pct_change"),
            "source": row.get("source"),
        }

__all__ = ["FinanceMarketDataError", "FinanceMarketDataService"]
