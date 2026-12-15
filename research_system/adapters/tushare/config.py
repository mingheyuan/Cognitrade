from __future__ import annotations

from typing import Protocol, TypeVar

Adapter_co = TypeVar("Adapter_co", covariant=True)
Adapter = TypeVar("Adapter")


class EndpointSettings(Protocol):
    @property
    def tushare_proxy_token(self) -> str | None: ...
    @property
    def tushare_proxy_url(self) -> str: ...
    @property
    def tushare_token(self) -> str | None: ...
    @property
    def tushare_request_timeout_seconds(self) -> float: ...


class AdapterFactory(Protocol[Adapter_co]):
    def __call__(
        self, token: str, /, *, endpoint: str | None = ..., timeout: float, source_id: str
    ) -> Adapter_co: ...


def configured_tushare_adapters(
    settings: EndpointSettings, suffix: str, adapter_class: AdapterFactory[Adapter]
) -> dict[str, Adapter]:
    """Keep the two credentials and source identities separate in every skill."""
    adapters: dict[str, Adapter] = {}
    if settings.tushare_proxy_token:
        adapters[f"tushare_proxy_{suffix}"] = adapter_class(
            settings.tushare_proxy_token,
            endpoint=settings.tushare_proxy_url,
            timeout=settings.tushare_request_timeout_seconds,
            source_id="tushare_proxy",
        )
    if settings.tushare_token:
        adapters[f"tushare_{suffix}"] = adapter_class(
            settings.tushare_token,
            timeout=settings.tushare_request_timeout_seconds,
            source_id="tushare",
        )
    return adapters
