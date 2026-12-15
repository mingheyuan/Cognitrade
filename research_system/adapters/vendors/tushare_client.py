"""Public SDK entry points used by the pinned native source policy."""

from research_system.adapters.tushare import client as _client
from research_system.adapters.tushare.client import (
    TushareClientError,
    create_tushare_client,
    validate_tushare_endpoint,
)

DEFAULT_TUSHARE_PROXY_URL = _client.DEFAULT_TUSHARE_PROXY_URL
DEFAULT_TUSHARE_TIMEOUT_SECONDS = _client.DEFAULT_TUSHARE_TIMEOUT_SECONDS

__all__ = ["TushareClientError", "create_tushare_client", "validate_tushare_endpoint"]
