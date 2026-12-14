from __future__ import annotations

from typing import Any

from research_system.runtime.platform.settings import Settings


def configured_tushare_adapters(settings: Settings, suffix: str, adapter_class: Any) -> dict[str, Any]:
    """Keep the two credentials and source identities separate in every skill."""
    adapters: dict[str, Any] = {}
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
