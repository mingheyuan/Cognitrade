"""SDK errors and proxy decoding without a live data source."""

from __future__ import annotations

import sys
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

from research_system.adapters.tushare import client
from research_system.adapters.vendors import tushare_client as public


def test_pinned_native_policy_and_adapter_use_the_same_transport() -> None:
    assert public.create_tushare_client is client.create_tushare_client
    assert public.TushareClientError is client.TushareClientError
    assert public.validate_tushare_endpoint is client.validate_tushare_endpoint
    assert public.DEFAULT_TUSHARE_PROXY_URL == client.DEFAULT_TUSHARE_PROXY_URL
    assert public.DEFAULT_TUSHARE_TIMEOUT_SECONDS == client.DEFAULT_TUSHARE_TIMEOUT_SECONDS


@pytest.mark.parametrize("point", ["open", "query", "resize"])
def test_sdk_rejections_are_counted_and_sanitized(point: str, caplog: pytest.LogCaptureFixture) -> None:
    denied = Exception("no permission /?token=private-token")
    sdk = MagicMock()
    factory = MagicMock(return_value=sdk)
    if point == "open":
        factory.side_effect = denied
    elif point == "query":
        sdk.query.side_effect = denied
    else:
        factory.side_effect = [sdk, denied]
    with patch.dict(sys.modules, {"tushare": SimpleNamespace(pro_api=factory)}):
        if point == "open":
            with pytest.raises(PermissionError) as caught:
                client.create_tushare_client("private-token", timeout=10)
        else:
            handle = client.create_tushare_client("private-token", timeout=10)
            if point == "resize":
                with pytest.raises(PermissionError) as caught:
                    handle.set_timeout(2)
                assert handle.timeout == 10
                handle.daily()
                sdk.query.assert_called_once_with("daily", fields="")
            else:
                with pytest.raises(PermissionError) as caught:
                    handle.daily()
    assert str(caught.value) == "tushare permission denied"
    assert caught.value.__context__ is None
    assert "private-token" not in caplog.text
    assert "tushare.sdk failed type=Exception count=" in caplog.text


@pytest.mark.parametrize(
    "payload",
    [
        None,
        {"code": 0, "data": None},
        {"code": 0, "data": {"fields": [1], "items": []}},
        {"code": 0, "data": {"fields": ["day"], "items": [[1, 2]]}},
        {"code": 0, "data": {"fields": ["day"], "items": ["1"]}},
    ],
)
def test_proxy_rejects_malformed_tables(payload: object) -> None:
    with pytest.raises(client.TushareClientError, match="invalid response schema"):
        client.parse_proxy_table("tushare_proxy", payload)


def test_proxy_keeps_nullable_cells_and_empty_columns() -> None:
    table = {"fields": ["date", "price"], "items": [["20261201", None]]}
    assert client.parse_proxy_table("tushare_proxy", {"code": 0, "data": table}) == (
        ["date", "price"],
        [["20261201", None]],
    )
    empty = {"fields": ["date"], "items": []}
    assert client.parse_proxy_table("tushare_proxy", {"code": 0, "data": empty}) == (["date"], [])
