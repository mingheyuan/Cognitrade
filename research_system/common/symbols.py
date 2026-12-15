"""Security identifiers at provider, query and price-evidence boundaries."""

from __future__ import annotations

import re

SIX_DIGIT_CODE = re.compile(r"(?<!\d)(\d{6})(?!\d)")


def normalize_code(value: object) -> str:
    """Normalize a provider key without inferring an exchange or padding digits."""
    return str(value).strip().upper() if value else ""


def parse_security_symbol(value: object) -> str:
    """Resolve a security master entry, preserving alphanumeric tickers."""
    text = normalize_code(value)
    hk = re.fullmatch(r"(?:HK(\d{1,5})|(\d{1,5})\.HK)", text)
    if hk:
        return f"{(hk[1] or hk[2]).zfill(5)}.HK"
    if re.fullmatch(r"[A-Z][A-Z0-9.\-]{0,9}", text):
        return text
    match = SIX_DIGIT_CODE.search(text)
    return match[1] if match else ""


def parse_margin_code(value: object) -> str:
    """AKShare margin tables may store a zero-padded code as a decimal."""
    raw = str(value or "").strip().removesuffix(".0")
    return raw.zfill(6) if raw.isdigit() and len(raw) <= 6 else raw


def parse_code_digits(symbol: str) -> str:
    return "".join(char for char in str(symbol) if char.isdigit())[-6:]


def parse_six_digit_code(symbol: str) -> str:
    return parse_code_digits(symbol).zfill(6)


def exchange_suffix(code: str) -> str:
    """Use the three-market classification of BaoStock fundamentals."""
    if code.startswith(("5", "6", "9")):
        return "SH"
    if code.startswith(("4", "8")):
        return "BJ"
    return "SZ"


def parse_baostock_fundamental_code(symbol: str) -> str:
    digits = parse_code_digits(symbol)
    return f"{exchange_suffix(digits).lower()}.{digits}"


def parse_baostock_market_code(symbol: str) -> str:
    """Daily bars use the two-market convention, even for 4/8 prefixes."""
    raw = str(symbol).lower().replace("sh", "").replace("sz", "").replace(".", "")[-6:]
    exchange = "sh" if raw.startswith(("5", "6", "9")) else "sz"
    return f"{exchange}.{raw}"


def parse_price_evidence_code(symbol: str) -> str:
    match = re.fullmatch(r"(\d{6})(?:\.(SH|SZ))?", str(symbol).upper())
    if not match or not match[1].startswith(("0", "3", "6")):
        raise ValueError("BaoStock price evidence supports Shanghai/Shenzhen A shares only")
    return f"{'sh' if match[1].startswith('6') else 'sz'}.{match[1]}"
