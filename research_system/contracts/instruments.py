"""Stock identity used by both provider lookups and the market-data resolver."""

from __future__ import annotations

import re
from enum import StrEnum

from pydantic import BaseModel, ConfigDict, Field, computed_field, field_validator


class AssetType(StrEnum):
    """Stable asset identities understood by the market-data boundary."""

    STOCK = "stock"
    EXCHANGE_FUND = "exchange_fund"
    OTC_FUND = "otc_fund"
    INDEX = "index"


class SecurityIdentityError(ValueError):
    """A public, machine-readable identity resolution failure."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = str(code)
        self.message = str(message)


class SecurityIdentity(BaseModel):
    """Canonical security identity used before a collection contract is chosen.

    ``symbol`` is deliberately namespace-safe: mainland exchange instruments use
    an exchange suffix, while OTC fund codes remain bare six-digit identifiers.
    The existing stock storage model can strip the suffix at its compatibility
    boundary, but callers must never infer an asset type from the bare code again.
    """

    model_config = ConfigDict(extra="forbid", frozen=True)

    symbol: str = Field(min_length=1, max_length=64)
    code: str = Field(min_length=1, max_length=32)
    asset_type: AssetType
    market: str = Field(min_length=1, max_length=32)
    exchange: str = Field(min_length=1, max_length=32)
    exchange_timezone: str = Field(min_length=1, max_length=64)
    security_type: str = Field(min_length=1, max_length=32)
    name: str | None = Field(default=None, max_length=256)
    currency: str = Field(default="CNY", min_length=3, max_length=8)
    resolution_source: str = Field(min_length=1, max_length=64)

    @field_validator("symbol", "code", "market", "exchange", "currency")
    @classmethod
    def _upper_identifiers(cls, value: str) -> str:
        return value.strip().upper()

    @field_validator("security_type", "exchange_timezone", "resolution_source")
    @classmethod
    def _strip_identifiers(cls, value: str) -> str:
        return value.strip()

    @computed_field
    def instrument_id(self) -> str:
        return f"{self.asset_type.value}:{self.exchange}:{self.code}"

    @property
    def is_fund(self) -> bool:
        return self.asset_type in {AssetType.EXCHANGE_FUND, AssetType.OTC_FUND}


A_SHARE_CODE = re.compile(
    r"^(?:(?P<prefix>SH|SZ|BJ))?(?P<code>\d{6})(?:\.(?P<suffix>SH|SZ|BJ))?$",
    re.IGNORECASE,
)
HK_CODE = re.compile(
    r"^(?:HK(?P<prefix>\d{1,5})|SEHK\.(?P<sehk>\d{1,5})|(?P<suffix>\d{1,5})\.HK)$",
    re.IGNORECASE,
)
US_CODE = re.compile(r"^(?P<ticker>[A-Z][A-Z0-9.\-]{0,9})$")

_SH_STOCK_PREFIXES = (
    "600",
    "601",
    "603",
    "605",
    "606",
    "688",
    "689",
)
_SZ_STOCK_PREFIXES = ("000", "001", "002", "003", "300", "301")
_BJ_STOCK_PREFIXES = ("4", "8", "92")



class StockIdentityResolver:
    """Resolve an explicitly requested stock without consulting a fund catalog."""

    def resolve_stock(self, symbol: str, *, name: str | None = None) -> SecurityIdentity:
        raw = str(symbol or "").strip().upper()
        hk_match = HK_CODE.fullmatch(raw)
        if hk_match is not None:
            code = (
                hk_match.group("prefix")
                or hk_match.group("sehk")
                or hk_match.group("suffix")
                or ""
            ).zfill(5)
            return SecurityIdentity(
                symbol=f"{code}.HK",
                code=code,
                asset_type=AssetType.STOCK,
                market="HK_EQUITY",
                exchange="HKEX",
                exchange_timezone="Asia/Hong_Kong",
                security_type="stock",
                name=self._text(name),
                currency="HKD",
                resolution_source="stock_symbol",
            )

        a_share = A_SHARE_CODE.fullmatch(raw)
        if a_share is not None:
            code = a_share.group("code")
            exchange = self._stock_exchange(code)
            if exchange is None:
                raise SecurityIdentityError(
                    "invalid_stock_symbol",
                    f"{code} 不属于受支持的 A 股股票代码范围",
                )
            prefix = (a_share.group("prefix") or "").upper()
            suffix = (a_share.group("suffix") or "").upper()
            if prefix and suffix and prefix != suffix:
                raise SecurityIdentityError(
                    "security_exchange_mismatch",
                    f"{symbol} 同时声明了冲突的交易所前后缀",
                )
            declared_exchange = prefix or suffix
            if declared_exchange and declared_exchange != exchange:
                raise SecurityIdentityError(
                    "security_exchange_mismatch",
                    f"{code} 的交易所应为 {exchange}，而不是 {declared_exchange}",
                )
            return SecurityIdentity(
                symbol=f"{code}.{exchange}",
                code=code,
                asset_type=AssetType.STOCK,
                market="CN_EQUITY",
                exchange=exchange,
                exchange_timezone="Asia/Shanghai",
                security_type="stock",
                name=self._text(name),
                currency="CNY",
                resolution_source="stock_symbol",
            )

        us_match = US_CODE.fullmatch(re.sub(r"\.(?:US|NYSE|NASDAQ)$", "", raw))
        if us_match is not None:
            ticker = us_match.group("ticker")
            return SecurityIdentity(
                symbol=ticker,
                code=ticker,
                asset_type=AssetType.STOCK,
                market="US_EQUITY",
                exchange="US",
                exchange_timezone="America/New_York",
                security_type="stock",
                name=self._text(name),
                currency="USD",
                resolution_source="stock_symbol",
            )
        raise SecurityIdentityError("invalid_stock_symbol", f"不支持的股票代码：{symbol}")

    @staticmethod
    def _stock_exchange(code: str) -> str | None:
        if code.startswith(_SH_STOCK_PREFIXES):
            return "SH"
        if code.startswith(_SZ_STOCK_PREFIXES):
            return "SZ"
        if code.startswith(_BJ_STOCK_PREFIXES):
            return "BJ"
        return None

    @staticmethod
    def _text(value: object) -> str | None:
        normalized = str(value or "").strip()
        return normalized or None
