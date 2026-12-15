"""Differences between provider ticker formats and market request validation."""

import pytest

from research_system.common.symbols import (
    exchange_suffix,
    normalize_code,
    parse_baostock_fundamental_code,
    parse_baostock_market_code,
    parse_margin_code,
    parse_price_evidence_code,
    parse_security_symbol,
    parse_six_digit_code,
)
from research_system.market_data.service import (
    MarketDataServiceError,
    parse_market_symbol,
)


def test_request_requires_a_symbol_but_provider_fields_can_be_empty() -> None:
    assert normalize_code(None) == ""
    assert normalize_code(" 000001.sz ") == parse_market_symbol(" 000001.sz ") == "000001.SZ"
    with pytest.raises(MarketDataServiceError) as exc:
        parse_market_symbol(" ")
    assert exc.value.code == "market_data_symbol_missing"


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("HK700", "00700.HK"),
        ("5.hk", "00005.HK"),
        ("brk.b", "BRK.B"),
        ("600519.sh", "600519"),
        ("sh600519", "SH600519"),
        ("贵州茅台 600519", "600519"),
        ("1234567", ""),
        ("", ""),
    ],
)
def test_security_master_identifiers(raw: str, expected: str) -> None:
    assert parse_security_symbol(raw) == expected


def test_numeric_margin_cells_and_embedded_codes() -> None:
    assert parse_margin_code(1.0) == "000001"
    assert parse_margin_code(" 000001.SZ ") == "000001.SZ"
    assert parse_margin_code("1234567") == "1234567"
    assert parse_six_digit_code("sz.1") == "000001"
    assert parse_six_digit_code("1234567") == "234567"


@pytest.mark.parametrize(
    ("code", "exchange"),
    [("688256", "SH"), ("510300", "SH"), ("900901", "SH"), ("300750", "SZ"), ("430001", "BJ")],
)
def test_fundamental_and_daily_quotes_use_different_exchange_sets(code: str, exchange: str) -> None:
    assert exchange_suffix(code) == exchange
    assert parse_baostock_fundamental_code(code) == f"{exchange.lower()}.{code}"
    daily = "sh" if exchange == "SH" else "sz"
    assert parse_baostock_market_code(code) == f"{daily}.{code}"


def test_price_evidence_uses_a_stricter_symbol_contract() -> None:
    assert parse_price_evidence_code("600519.sh") == "sh.600519"
    assert parse_price_evidence_code("000001") == "sz.000001"
    for invalid in ("900901", "430001.BJ", "510300", "sz.000001", " 600519 "):
        with pytest.raises(ValueError, match="Shanghai/Shenzhen"):
            parse_price_evidence_code(invalid)
