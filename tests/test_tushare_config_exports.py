from types import SimpleNamespace

from research_system.adapters.tushare import config
from research_system.adapters.vendors import tushare_adapter_config as exports


def test_endpoint_factories_share_the_public_configuration_contract() -> None:
    assert exports.configured_tushare_adapters is config.configured_tushare_adapters
    assert exports.AdapterFactory is config.AdapterFactory
    assert exports.EndpointSettings is config.EndpointSettings


def test_proxy_and_official_receive_their_own_settings_in_order() -> None:
    settings = SimpleNamespace(
        tushare_proxy_token="proxy-token",
        tushare_token="official-token",
        tushare_proxy_url="https://example.invalid",
        tushare_request_timeout_seconds=8.0,
    )
    endpoints = config.configured_tushare_adapters(settings, "snapshot", _endpoint)
    assert list(endpoints.items()) == [
        (
            "tushare_proxy_snapshot",
            ("proxy-token", "https://example.invalid", 8.0, "tushare_proxy"),
        ),
        ("tushare_snapshot", ("official-token", None, 8.0, "tushare")),
    ]


def _endpoint(
    token: str, /, *, endpoint: str | None = None, timeout: float, source_id: str
) -> tuple[str, str | None, float, str]:
    return token, endpoint, timeout, source_id
