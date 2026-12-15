"""Offline contracts for the two TuShare source identities and SDK frame decoding."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date
from pathlib import Path

import pandas as pd
import pytest

from research_system.adapters.tushare.mapping import frame_records, tushare_code
from research_system.adapters.vendors import tushare_utils
from research_system.adapters.vendors.tushare_adapter_config import (
    configured_tushare_adapters,
)
from research_system.runtime.platform.settings import Settings


@dataclass(frozen=True)
class ConfiguredEndpoint:
    token: str
    timeout: float
    source_id: str
    endpoint: str | None = None


@pytest.mark.parametrize("proxy,official", [(False, False), (True, False), (False, True), (True, True)])
def test_configured_endpoints_are_distinct_and_ordered(tmp_path: Path, proxy: bool, official: bool) -> None:
    settings = Settings.from_env(tmp_path).model_copy(
        update={
            "tushare_token": "official" if official else None,
            "tushare_proxy_token": "proxy" if proxy else None,
            "tushare_proxy_url": "https://example.invalid",
            "tushare_request_timeout_seconds": 7.5,
        }
    )
    configured = configured_tushare_adapters(settings, "market", ConfiguredEndpoint)
    expected: list[tuple[str, ConfiguredEndpoint]] = []
    if proxy:
        expected.append(
            (
                "tushare_proxy_market",
                ConfiguredEndpoint("proxy", 7.5, "tushare_proxy", "https://example.invalid"),
            )
        )
    if official:
        expected.append(("tushare_market", ConfiguredEndpoint("official", 7.5, "tushare")))
    assert list(configured.items()) == expected


@pytest.mark.parametrize(
    "symbol,expected",
    [
        ("SH.600000", "600000.SH"),
        (" 600000.SH ", "600000.SH"),
        ("600000.sz", "600000.SZ"),
        ("920001", "920001.BJ"),
        ("bj800000", "800000.BJ"),
        ("000001", "000001.SZ"),
        ("500000", "500000.SH"),
    ],
)
def test_ticker_explicit_exchange_wins_over_code_prefix(symbol: str, expected: str) -> None:
    assert tushare_utils.tushare_code is tushare_code
    assert tushare_code(symbol) == expected


def test_frame_cells_and_order_are_preserved() -> None:
    assert tushare_utils.frame_records is frame_records
    source = pd.DataFrame([{1: date(2026, 12, 1), "close": 0.0}, {1: date(2026, 12, 2), "close": float("nan")}])
    assert frame_records(source) == [{"1": "2026-12-01", "close": 0.0}, {"1": "2026-12-02", "close": None}]
    assert frame_records(pd.DataFrame(columns=["close"])) == []
    assert frame_records(None) == []
