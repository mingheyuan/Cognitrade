"""Provider stock codes and persisted security identities use the same rules."""

import pytest

from research_system.contracts import instruments
from research_system.market_data.instruments import (
    SecurityIdentity,
    SecurityIdentityError,
    SecurityIdentityResolver,
)


@pytest.mark.parametrize(
    ("symbol", "instrument_id"),
    [
        ("SH600519", "stock:SH:600519"),
        ("000001", "stock:SZ:000001"),
        ("HK700", "stock:HKEX:00700"),
        ("AAPL.NASDAQ", "stock:US:AAPL"),
    ],
)
def test_shared_stock_identity_keeps_the_serialized_identifier(
    symbol: str, instrument_id: str,
) -> None:
    stock = instruments.StockIdentityResolver().resolve_stock(symbol)
    assert type(stock) is SecurityIdentity
    assert SecurityIdentityResolver().resolve_stock(symbol) == stock
    assert stock.model_dump(mode="json")["instrument_id"] == instrument_id
    assert isinstance(SecurityIdentity.instrument_id, property)


def test_explicit_stock_lookup_cannot_return_an_otc_fund() -> None:
    assert SecurityIdentityResolver().resolve("020464").is_fund
    with pytest.raises(SecurityIdentityError) as caught:
        instruments.StockIdentityResolver().resolve_stock("020464")
    assert caught.value.code == "invalid_stock_symbol"
