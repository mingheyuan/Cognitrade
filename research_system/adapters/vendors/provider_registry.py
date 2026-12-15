from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, replace
from importlib.util import find_spec
from types import MappingProxyType
from typing import Literal

from research_system.adapters.vendors.data_source_registry import DataSourceRegistry
from research_system.runtime.platform.settings import Settings

ProviderAccess = Literal["sdk", "http", "browser", "official_disclosure", "search", "api"]


@dataclass(frozen=True)
class ProviderSpec:
    provider_id: str
    source_id: str
    vendor_name: str
    markets: tuple[str, ...]
    dims: tuple[str, ...]
    access: ProviderAccess
    requires_key: bool = False
    dependency: str | None = None
    priority: int = 100
    enabled: bool = True
    notes: str = ""
    data_support: Literal["provider_defined", "partial", "no_equivalent_api"] = "provider_defined"


@dataclass(frozen=True, slots=True)
class DimensionRoute:
    """Native wave policy. Serial lanes and individual HTTP calls have separate deadlines.

    Historical support includes dated inputs. Recovery means the collector has
    a dedicated repair step for an incomplete snapshot, not a network retry.
    """

    providers: tuple[ProviderSpec, ...]
    timeout_seconds: float | None
    supports_history: bool
    recoverable: bool


_CN_EQUITY = ("cn", "cn_equity")
_CN_INDEX = ("cn", "cn_equity", "cn_index")
_GLOBAL_EQUITY = (*_CN_EQUITY, "hk_equity", "us_equity")
_GLOBAL_INDEX = (*_CN_INDEX, "hk_equity", "us_equity")


def _tushare_pair(dim: str, markets: tuple[str, ...], access: ProviderAccess) -> tuple[ProviderSpec, ProviderSpec]:
    official = ProviderSpec(
        f"tushare_{dim}",
        "tushare",
        "tushare",
        markets,
        (dim,),
        access,
        requires_key=True,
        dependency="tushare",
        priority=1,
        notes="Official TuShare endpoint; used after the configured proxy and before other sources. Coverage and API permission are checked during acquisition.",
        data_support="no_equivalent_api" if dim == "contests" else "partial",
    )

    proxy = replace(
        official,
        provider_id=f"tushare_proxy_{dim}",
        source_id="tushare_proxy",
        vendor_name="tushare_proxy",
        dependency=None,
        priority=0,
        notes="Configured third-party TuShare-compatible endpoint; first priority, independent credentials and provenance.",
    )
    return proxy, official


# Order within each priority tier is visible in the cross-dimension catalogue.
_TUSHARE = {
    "market": _tushare_pair("market", _GLOBAL_INDEX, "http"),
    "fundamental": _tushare_pair("fundamental", _GLOBAL_EQUITY, "http"),
    "lhb": _tushare_pair("lhb", _CN_EQUITY, "api"),
    "capital_flow": _tushare_pair("capital_flow", _CN_EQUITY, "api"),
    "kline": _tushare_pair("kline", _CN_EQUITY, "api"),
    "macro": _tushare_pair("macro", _CN_EQUITY, "api"),
    "peers": _tushare_pair("peers", _CN_EQUITY, "api"),
    "chain": _tushare_pair("chain", _CN_EQUITY, "api"),
    "research": _tushare_pair("research", _CN_EQUITY, "api"),
    "industry": _tushare_pair("industry", _CN_EQUITY, "api"),
    "materials": _tushare_pair("materials", _CN_EQUITY, "api"),
    "futures": _tushare_pair("futures", _CN_EQUITY, "api"),
    "valuation": _tushare_pair("valuation", _CN_EQUITY, "api"),
    "governance": _tushare_pair("governance", _CN_EQUITY, "api"),
    "policy": _tushare_pair("policy", _CN_EQUITY, "api"),
    "moat": _tushare_pair("moat", _CN_EQUITY, "api"),
    "events": _tushare_pair("events", _CN_EQUITY, "api"),
    "sentiment": _tushare_pair("sentiment", _CN_EQUITY, "api"),
    "trap": _tushare_pair("trap", _CN_EQUITY, "api"),
    "contests": _tushare_pair("contests", _CN_EQUITY, "api"),
    "fund_holders": _tushare_pair("fund_holders", _CN_EQUITY, "api"),
    "similar_stocks": _tushare_pair("similar_stocks", _CN_EQUITY, "api"),
}


# Declared in query order. Only enabled, installed and authorized providers can participate.
DIMENSION_ROUTES: Mapping[str, DimensionRoute] = MappingProxyType({
    "market": DimensionRoute(
        (
            *_TUSHARE["market"],
            ProviderSpec(
                "akshare_market", "akshare", "akshare", _CN_INDEX, ("market",), "sdk",
                priority=10,
                notes="Primary market snapshot provider.",
            ),
            ProviderSpec(
                "efinance_market", "efinance", "efinance", _CN_EQUITY, ("market",), "sdk",
                dependency="efinance", priority=20,
                notes="Zero-key A/H/US market fallback aligned with UZI 3.9.4.",
            ),
            ProviderSpec(
                "baostock_market", "baostock", "baostock", _CN_INDEX, ("market",), "sdk",
                dependency="baostock", priority=40,
                notes="Fallback market snapshot provider.",
            ),
            ProviderSpec(
                "direct_http_market", "direct_http", "direct_http", ("cn", "cn_equity", "cn_index", "hk_equity", "us_equity", "global_equity"), ("market",), "http",
                priority=50,
                notes="EastMoney/Sina/Tencent/Yahoo/Stooq direct HTTP fallback chain.",
            ),
        ),
        timeout_seconds=90.0, supports_history=True, recoverable=True,
    ),
    "fundamental": DimensionRoute(
        (
            *_TUSHARE["fundamental"],
            ProviderSpec(
                "mx_api_fundamental", "mx_api", "mx_api", _GLOBAL_EQUITY, ("fundamental",), "api",
                requires_key=True, priority=5,
                notes="Authenticated EastMoney MX NLP snapshot provider.",
            ),
            ProviderSpec(
                "akshare_fundamental", "akshare", "akshare", _CN_EQUITY, ("fundamental",), "sdk",
                dependency="akshare", priority=10,
                notes="Primary fundamental snapshot provider.",
            ),
            ProviderSpec(
                "yfinance_fundamental", "yfinance", "yfinance", ("hk_equity", "us_equity", "global_equity"), ("fundamental",), "sdk",
                dependency="yfinance", priority=10,
                notes="HK/US/global financial statement provider.",
            ),
            ProviderSpec(
                "baostock_fundamental", "baostock", "baostock", _CN_EQUITY, ("fundamental",), "sdk",
                dependency="baostock", priority=30,
                notes="Zero-key quarterly statement and ratio fallback.",
            ),
            ProviderSpec(
                "cninfo_fundamental", "cninfo", "cninfo", _CN_EQUITY, ("fundamental",), "official_disclosure",
                enabled=False,
                notes="Reserved until an official-report metric parser is installed.",
            ),
        ),
        timeout_seconds=150.0, supports_history=True, recoverable=False,
    ),
    "notice": DimensionRoute(
        (
            ProviderSpec(
                "cninfo_notice", "cninfo", "cninfo", _CN_EQUITY, ("notice",), "official_disclosure",
                notes="Primary notice provider.",
            ),
            ProviderSpec(
                "sse_notice", "sse", "sse", _CN_EQUITY, ("notice",), "official_disclosure",
                enabled=False,
                notes="Reserved until the SSE notice adapter is installed.",
            ),
            ProviderSpec(
                "szse_notice", "szse", "szse", _CN_EQUITY, ("notice",), "official_disclosure",
                enabled=False,
                notes="Reserved until the SZSE notice adapter is installed.",
            ),
            ProviderSpec(
                "eastmoney_notice", "eastmoney", "eastmoney", _CN_EQUITY, ("notice",), "http",
                enabled=False,
                notes="Reserved until the EastMoney notice adapter is installed.",
            ),
        ),
        timeout_seconds=None, supports_history=False, recoverable=False,
    ),
    "sector": DimensionRoute(
        (
            ProviderSpec(
                "akshare_sector", "akshare", "akshare", ("cn", "cn_sector"), ("sector",), "sdk",
                notes="Primary sector snapshot provider.",
            ),
            ProviderSpec(
                "eastmoney_sector", "eastmoney", "eastmoney", ("cn", "cn_sector"), ("sector",), "http",
                enabled=False,
                notes="Reserved until an independent EastMoney sector adapter is installed.",
            ),
        ),
        timeout_seconds=None, supports_history=False, recoverable=False,
    ),
    "lhb": DimensionRoute(
        (
            *_TUSHARE["lhb"],
            ProviderSpec(
                "akshare_lhb", "akshare_lhb", "akshare", _CN_EQUITY, ("lhb",), "sdk",
                priority=10,
                notes="Primary lhb snapshot provider.",
            ),
            ProviderSpec(
                "yuncaijing_lhb", "yuncaijing", "playwright", _CN_EQUITY, ("lhb",), "browser",
                priority=30,
                notes="Explicitly enabled Playwright LHB evidence fallback.",
            ),
        ),
        timeout_seconds=90.0, supports_history=True, recoverable=True,
    ),
    "capital_flow": DimensionRoute(
        (
            *_TUSHARE["capital_flow"],
            ProviderSpec(
                "akshare_margin", "akshare", "akshare", _CN_EQUITY, ("capital_flow",), "sdk",
                dependency="akshare", priority=5,
                notes="Target-stock dated exchange margin detail after both TuShare endpoints.",
            ),
            ProviderSpec(
                "akshare_capital_flow", "em_data", "akshare", _CN_EQUITY, ("capital_flow",), "sdk",
                priority=10,
                notes="Primary capital flow snapshot provider.",
            ),
            ProviderSpec(
                "efinance_capital_flow", "efinance", "efinance", _CN_EQUITY, ("capital_flow",), "sdk",
                dependency="efinance", priority=20,
                notes="Zero-key EastMoney individual capital-flow fallback.",
            ),
        ),
        timeout_seconds=180.0, supports_history=True, recoverable=True,
    ),
    "sentiment": DimensionRoute(
        (
            *_TUSHARE["sentiment"],
            ProviderSpec(
                "akshare_sentiment", "em_data", "akshare", _CN_EQUITY, ("sentiment",), "sdk",
                priority=10,
                notes="Primary sentiment snapshot provider.",
            ),
            ProviderSpec(
                "ddgs_sentiment", "ddgs", "ddgs", _GLOBAL_EQUITY, ("sentiment",), "search",
                dependency="ddgs", priority=20,
            ),
            ProviderSpec(
                "uzi_news_sentiment", "jin10_flash", "uzi_news_http", _GLOBAL_EQUITY, ("sentiment",), "http",
                priority=30,
            ),
            ProviderSpec(
                "hottrend_sentiment", "hottrend", "hottrend", _GLOBAL_EQUITY, ("sentiment",), "http",
                priority=40,
            ),
        ),
        timeout_seconds=90.0, supports_history=True, recoverable=False,
    ),
    "events": DimensionRoute(
        (
            *_TUSHARE["events"],
            ProviderSpec(
                "akshare_events", "cninfo", "akshare", _CN_EQUITY, ("events",), "sdk",
                priority=10,
                notes="Primary event snapshot provider built on cninfo disclosures.",
            ),
            ProviderSpec(
                "uzi_news_events", "jin10_flash", "uzi_news_http", _GLOBAL_EQUITY, ("events",), "http",
                priority=20,
            ),
            ProviderSpec(
                "ddgs_events", "ddgs", "ddgs", _GLOBAL_EQUITY, ("events",), "search",
                dependency="ddgs", priority=30,
            ),
        ),
        timeout_seconds=120.0, supports_history=True, recoverable=False,
    ),
    "policy": DimensionRoute(
        (
            *_TUSHARE["policy"],
            ProviderSpec(
                "ddgs_policy", "ddgs", "ddgs", ("cn", "cn_sector", "hk_equity", "us_equity"), ("policy",), "search",
                dependency="ddgs", priority=20,
            ),
            ProviderSpec(
                "uzi_news_policy", "jin10_flash", "uzi_news_http", ("cn", "cn_sector", "hk_equity", "us_equity"), ("policy",), "http",
                priority=30,
            ),
            ProviderSpec(
                "akshare_policy", "akshare", "akshare", ("cn", "cn_sector"), ("policy",), "sdk",
                notes="Primary policy snapshot provider derived from catalyst signals.",
            ),
        ),
        timeout_seconds=150.0, supports_history=True, recoverable=False,
    ),
    "contests": DimensionRoute(
        (
            *_TUSHARE["contests"],
            ProviderSpec(
                "uzi_contests_multi", "guba_em_list", "uzi_contests", _GLOBAL_EQUITY, ("contests",), "http",
                priority=20,
                notes="Public contest evidence chain; authenticated Xueqiu is separately policy-gated.",
            ),
            ProviderSpec(
                "xueqiu_contests", "xueqiu", "xueqiu", _CN_EQUITY, ("contests",), "browser",
                requires_key=True,
                notes="Authenticated Xueqiu cube source; disabled unless the global sensitive-source switch, xueqiu allowlist entry and cookie are all configured.",
            ),
        ),
        timeout_seconds=90.0, supports_history=False, recoverable=False,
    ),
    "kline": DimensionRoute(
        (
            *_TUSHARE["kline"],
            ProviderSpec(
                "uzi_kline_multi", "em_push2", "uzi_market_chain", _GLOBAL_EQUITY, ("kline",), "http",
                priority=10,
                notes="Same executable market fallback chain as market snapshots, requested with a one-year window.",
            ),
        ),
        timeout_seconds=90.0, supports_history=True, recoverable=True,
    ),
    "macro": DimensionRoute(
        (
            *_TUSHARE["macro"],
            ProviderSpec(
                "uzi_macro_multi", "ddgs", "uzi_macro", _GLOBAL_EQUITY, ("macro",), "search",
                dependency="ddgs", priority=10,
            ),
        ),
        timeout_seconds=90.0, supports_history=True, recoverable=False,
    ),
    "peers": DimensionRoute(
        (
            *_TUSHARE["peers"],
            ProviderSpec("uzi_peers_multi", "em_data", "uzi_peers", _CN_EQUITY, ("peers",), "sdk", priority=10),
        ),
        timeout_seconds=90.0, supports_history=True, recoverable=False,
    ),
    "chain": DimensionRoute(
        (
            *_TUSHARE["chain"],
            ProviderSpec("uzi_chain_multi", "em_data", "uzi_chain", _CN_EQUITY, ("chain",), "sdk", priority=10),
        ),
        timeout_seconds=90.0, supports_history=True, recoverable=False,
    ),
    "research": DimensionRoute(
        (
            *_TUSHARE["research"],
            ProviderSpec("uzi_research_multi", "em_data", "uzi_research", _CN_EQUITY, ("research",), "sdk", priority=10),
        ),
        timeout_seconds=180.0, supports_history=True, recoverable=False,
    ),
    "industry": DimensionRoute(
        (
            *_TUSHARE["industry"],
            ProviderSpec("uzi_industry_multi", "em_data", "uzi_industry", _CN_EQUITY, ("industry",), "sdk", priority=10),
        ),
        timeout_seconds=90.0, supports_history=True, recoverable=False,
    ),
    "materials": DimensionRoute(
        (
            *_TUSHARE["materials"],
            ProviderSpec(
                "uzi_materials_multi", "ddgs", "uzi_materials", _CN_EQUITY, ("materials",), "search",
                dependency="ddgs", priority=10,
            ),
        ),
        timeout_seconds=90.0, supports_history=True, recoverable=False,
    ),
    "futures": DimensionRoute(
        (
            *_TUSHARE["futures"],
            ProviderSpec(
                "uzi_futures_multi", "ddgs", "uzi_futures", _CN_EQUITY, ("futures",), "search",
                dependency="ddgs", priority=10,
            ),
        ),
        timeout_seconds=90.0, supports_history=True, recoverable=False,
    ),
    "valuation": DimensionRoute(
        (
            *_TUSHARE["valuation"],
            ProviderSpec(
                "uzi_valuation_multi", "em_push2", "uzi_valuation", _GLOBAL_EQUITY, ("valuation",), "http",
                priority=10,
            ),
        ),
        timeout_seconds=150.0, supports_history=True, recoverable=True,
    ),
    "governance": DimensionRoute(
        (
            *_TUSHARE["governance"],
            ProviderSpec(
                "uzi_governance_multi", "cninfo", "uzi_governance", _GLOBAL_EQUITY, ("governance",), "http",
                priority=10,
            ),
        ),
        timeout_seconds=180.0, supports_history=True, recoverable=True,
    ),
    "moat": DimensionRoute(
        (
            *_TUSHARE["moat"],
            ProviderSpec(
                "uzi_moat_multi", "ddgs", "uzi_moat", _GLOBAL_EQUITY, ("moat",), "search",
                dependency="ddgs", priority=10,
            ),
        ),
        timeout_seconds=90.0, supports_history=True, recoverable=False,
    ),
    "trap": DimensionRoute(
        (
            *_TUSHARE["trap"],
            ProviderSpec(
                "uzi_trap_multi", "ddgs", "uzi_trap", _GLOBAL_EQUITY, ("trap",), "search",
                dependency="ddgs", priority=10,
            ),
        ),
        timeout_seconds=90.0, supports_history=True, recoverable=False,
    ),
    "fund_holders": DimensionRoute(
        (
            *_TUSHARE["fund_holders"],
            ProviderSpec("uzi_fund_holders", "em_data", "akshare", _CN_EQUITY, ("fund_holders",), "sdk", priority=10),
        ),
        timeout_seconds=120.0, supports_history=True, recoverable=False,
    ),
    "similar_stocks": DimensionRoute(
        (
            *_TUSHARE["similar_stocks"],
            ProviderSpec(
                "uzi_similar_stocks", "em_data", "akshare", _CN_EQUITY, ("similar_stocks",), "sdk",
                priority=10,
            ),
        ),
        timeout_seconds=120.0, supports_history=True, recoverable=False,
    ),
    "fund": DimensionRoute(
        (
            ProviderSpec(
                "eastmoney_fund", "eastmoney", "eastmoney", ("cn",), ("fund",), "http",
                notes="Public fund catalog, ranking, NAV, holdings, manager tenure and scale/share source.",
            ),
            ProviderSpec(
                "danjuan_fund", "danjuan_public", "danjuan", ("cn",), ("fund",), "http",
                notes="Public no-login fund overview and benchmark-performance source.",
            ),
        ),
        timeout_seconds=None, supports_history=False, recoverable=False,
    ),
})

# Global priorities are stable across dimensions, even when the native wave
# order differs from the original order of the other sources.
_PROVIDERS = MappingProxyType(
    {
        **{p.provider_id: p for pair in _TUSHARE.values() for p in pair},
        **{p.provider_id: p for route in DIMENSION_ROUTES.values() for p in route.providers},
    }
)


class VendorProviderRegistry:
    def __init__(self, settings: Settings, data_sources: DataSourceRegistry | None = None) -> None:
        self.settings = settings
        self.data_sources = data_sources or DataSourceRegistry()

    def get(self, provider_id: str) -> ProviderSpec | None:
        return _PROVIDERS.get(provider_id)

    def list_all(self) -> list[ProviderSpec]:
        return sorted(_PROVIDERS.values(), key=lambda provider: (self.priority_tier(provider), provider.priority))

    def get_provider_chain(self, dim: str, market: str) -> list[ProviderSpec]:
        route = DIMENSION_ROUTES.get(dim.strip().lower())
        if route is None:
            return []
        normalized_market = market.strip().lower()
        ordered = [
            provider
            for provider in route.providers
            if provider.enabled
            and self._credentials_available(provider)
            and (normalized_market in provider.markets or "cn" in provider.markets and normalized_market.startswith("cn_"))
        ]
        override = self._env_override(dim)
        if not override:
            return ordered

        eligible = {provider.provider_id: provider for provider in ordered}
        resolved = [eligible[item] for item in dict.fromkeys(override) if item in eligible]
        if not resolved:
            return ordered
        # Legacy dimension overrides select/order the remaining fallbacks.  They
        # cannot silently put AkShare (or another source) before configured
        # TuShare endpoints.  Removing an endpoint's credential disables it.
        preferred = [provider for provider in ordered if self.priority_tier(provider) < 2]
        fallbacks = [provider for provider in resolved if self.priority_tier(provider) == 2]
        return preferred + fallbacks

    @staticmethod
    def priority_tier(provider: ProviderSpec) -> int:
        if provider.source_id == "tushare_proxy":
            return 0
        if provider.source_id == "tushare":
            return 1
        return 2

    def source_confidence(self, provider: ProviderSpec | None) -> str:
        source = self.data_sources.get(provider.source_id) if provider else None
        return source.stability if source is not None else "low"

    def _credentials_available(self, provider: ProviderSpec) -> bool:
        if provider.dependency and find_spec(provider.dependency) is None:
            return False
        if provider.access == "browser":
            permitted = (
                self.settings.sensitive_sources_enabled
                and provider.source_id.lower() in self.settings.sensitive_source_allowlist
                and (provider.source_id != "xueqiu" or bool(self.settings.xueqiu_cookie))
            )
            return permitted and (provider.provider_id == "xueqiu_contests" or self.settings.browser_sources_enabled)
        if not provider.requires_key:
            return True
        if provider.source_id == "tushare_proxy":
            return bool(self.settings.tushare_proxy_token and self.settings.tushare_proxy_url)
        if provider.source_id == "tushare":
            return bool(self.settings.tushare_token)
        if provider.provider_id.startswith("mx_api_"):
            return bool(self.settings.mx_api_key)
        return False

    def _env_override(self, dim: str) -> list[str]:
        env_map = self.settings.provider_policy_overrides
        value = env_map.get(dim.strip().lower())
        if not value:
            return []
        return [item.strip() for item in value.split(",") if item.strip()]
