from __future__ import annotations

import logging
import math
import re
from collections.abc import Callable, Mapping
from functools import partial
from importlib import import_module
from itertools import count
from typing import Any, Protocol, TypeVar
from urllib.parse import urlsplit

from research_system.common.records import parse_required_record

_LOGGER = logging.getLogger(__name__)
_FAILURES = count(1)
T = TypeVar("T")

DEFAULT_TUSHARE_PROXY_URL = "https://tuaremax.top"
DEFAULT_TUSHARE_TIMEOUT_SECONDS = 15.0


class TushareClientError(RuntimeError):
    """A sanitized transport/API failure that provider fallback can record."""


def validate_tushare_endpoint(endpoint: str) -> str:
    """Keep credentials in the POST body and never follow an endpoint redirect."""

    normalized = str(endpoint).strip().rstrip("/")
    parsed = urlsplit(normalized)
    if (
        parsed.scheme != "https"
        or not parsed.hostname
        or parsed.username is not None
        or parsed.password is not None
        or parsed.query
        or parsed.fragment
    ):
        raise ValueError("tushare endpoint must be an HTTPS URL without credentials, query or fragment")
    return normalized


def _safe_error(source_id: str, message: str, *, code: object = None) -> Exception:
    lowered = message.lower()
    if any(value in lowered for value in ("429", "rate limit", "too many", "频次", "每分钟", "最多访问")):
        return TushareClientError(f"{source_id} rate limit")
    if any(
        value in lowered
        for value in (
            "permission",
            "unauthorized",
            "forbidden",
            "无权限",
            "没有权限",
            "没有接口",
            "token",
            "认证",
        )
    ):
        return PermissionError(f"{source_id} permission denied")
    if any(value in lowered for value in ("timeout", "timed out")):
        return TimeoutError(f"{source_id} request timeout")
    if any(value in lowered for value in ("json", "parse", "schema", "decode")):
        return TushareClientError(f"{source_id} invalid response schema")
    # Do not include remote messages, request URLs or arbitrary codes: third-party
    # error responses can echo credentials and query payloads.
    suffix = f" (code {code})" if isinstance(code, int) and not isinstance(code, bool) else ""
    return TushareClientError(f"{source_id} API request failed{suffix}")


class OfficialClient(Protocol):
    def query(self, api_name: str, fields: str, **params: Any) -> Any: ...


def _call_sdk(source_id: str, operation: Callable[[], T]) -> T:
    try:
        result = operation()
    except Exception as exc:  # noqa: BLE001 - TuShare SDK raises plain Exception for API and permission failures
        _LOGGER.error("tushare.sdk failed type=%s count=%d", type(exc).__name__, next(_FAILURES))
        failure = _safe_error(source_id, str(exc))
    else:
        return result
    # Keep upstream messages (which can echo credentials) off the public exception chain.
    raise failure


class _TushareClient:
    def __init__(self, token: str, *, endpoint: str | None, timeout: float, source_id: str) -> None:
        self.__token = token
        self.endpoint = endpoint
        self.timeout = timeout
        self.source_id = source_id
        if endpoint is None:
            self.__sdk_client = self._open_sdk(timeout)

    def _open_sdk(self, timeout: float) -> OfficialClient:
        # set_token writes shared state and can mix credentials between clients.
        client: OfficialClient = _call_sdk(
            self.source_id, lambda: import_module("tushare").pro_api(self.__token, timeout=timeout)
        )
        return client

    def __getattr__(self, name: str) -> Callable[..., Any]:
        if name.startswith("_"):
            raise AttributeError(name)
        return partial(self.query, name)

    def set_timeout(self, timeout: float) -> None:
        """Bound the next query by the caller's remaining source budget.

        The official SDK keeps its timeout on each instance. Rebuild only this
        client's SDK handle through its public constructor, avoiding private
        attribute patching or changes to another endpoint's concurrent client.
        """
        if not math.isfinite(timeout) or timeout <= 0:
            raise ValueError("tushare timeout must be positive and finite")
        if timeout == self.timeout:
            return
        if self.endpoint is None:
            self.__sdk_client = self._open_sdk(timeout)
        self.timeout = timeout

    def query(self, api_name: str, fields: str = "", **params: Any) -> Any:
        if not re.fullmatch(r"[a-z][a-z0-9_]*", api_name):
            raise ValueError("invalid tushare API name")
        if self.endpoint is None:
            return _call_sdk(self.source_id, lambda: self.__sdk_client.query(api_name, fields=fields, **params))
        return self._query_proxy(api_name, fields=fields, params=params)

    def _query_proxy(self, api_name: str, *, fields: str, params: Mapping[str, object]) -> Any:
        requests = import_module("requests")
        try:
            with requests.Session() as session:
                # The configured source URL is the destination; inherited HTTP
                # proxies must not silently route its credential elsewhere.
                session.trust_env = False
                response = session.post(
                    self.endpoint,
                    json={"api_name": api_name, "token": self.__token, "params": params, "fields": fields},
                    timeout=self.timeout,
                    allow_redirects=False,
                )
                status = response.status_code
                if status in (401, 403):
                    raise PermissionError(f"{self.source_id} permission denied")
                if status == 429:
                    raise TushareClientError(f"{self.source_id} rate limit")
                if status != 200:
                    raise TushareClientError(f"{self.source_id} HTTP request failed (status {status})")
                try:
                    payload = response.json()
                except (ValueError, TypeError):
                    raise TushareClientError(f"{self.source_id} invalid JSON response") from None
        except requests.Timeout:
            raise TimeoutError(f"{self.source_id} request timeout") from None
        except requests.RequestException:
            raise TushareClientError(f"{self.source_id} transport failed") from None
        columns, rows = parse_proxy_table(self.source_id, payload)
        return import_module("pandas").DataFrame(rows, columns=columns)


TushareClient = _TushareClient


def parse_proxy_table(
    source_id: str, payload: object
) -> tuple[list[str], list[list[object] | tuple[object, ...]]]:
    payload = parse_required_record(payload, lambda: TushareClientError(f"{source_id} invalid response schema"))
    if payload.get("code") != 0:
        raise _safe_error(source_id, str(payload.get("msg") or ""), code=payload.get("code")) from None
    data = payload.get("data")
    if (
        not isinstance(data, dict)
        or not isinstance(data.get("fields"), list)
        or not isinstance(data.get("items"), list)
    ):
        raise TushareClientError(f"{source_id} invalid response schema")
    columns, rows = data["fields"], data["items"]
    if not all(isinstance(column, str) for column in columns) or not all(
        isinstance(row, (list, tuple)) and len(row) == len(columns) for row in rows
    ):
        raise TushareClientError(f"{source_id} invalid response schema")
    return columns, rows


def _parse_token(token: str) -> str:
    normalized = str(token or "").strip()
    if not normalized:
        raise ValueError("tushare token is required")
    return normalized


def create_tushare_client(
    token: str,
    *,
    endpoint: str | None = None,
    timeout: float = DEFAULT_TUSHARE_TIMEOUT_SECONDS,
    source_id: str = "tushare",
) -> _TushareClient:
    """Create an isolated official SDK or compatible root-POST proxy client.

    No token is persisted or read from the SDK's global configuration. A proxy
    failure is raised to the caller, which owns the ordered provider fallback.
    """

    normalized_token = _parse_token(token)
    if not math.isfinite(timeout) or timeout <= 0:
        raise ValueError("tushare timeout must be positive and finite")
    if not re.fullmatch(r"[a-z][a-z0-9_]*", source_id):
        raise ValueError("invalid tushare source id")
    return _TushareClient(
        normalized_token,
        endpoint=validate_tushare_endpoint(endpoint) if endpoint is not None else None,
        timeout=timeout,
        source_id = source_id,
    )


def market_cache_source(client: object) -> str:
    """Keep the original market cache partition for an injected SDK client."""
    if isinstance(client, _TushareClient):
        source = client.source_id
    else:
        # External SDK clients can lack the validated source ID of our own client.
        source = str(getattr(client, "source_id", "") or "unknown")
    return source


def commodity_cache_source(client: object) -> str | None:
    """Return the original source partition for clients that cache commodities."""
    if isinstance(client, _TushareClient):
        # The SDK dispatcher treated the former flag lookup as a truthy API method.
        source_id = client.source_id
    # Injected SDKs may opt into caching or expose the legacy public client type.
    elif getattr(client, "enable_commodity_cache", False) or (
        type(client).__name__ == "TuShareClient"
        and type(client).__module__ == "research_system.adapters.vendors.tushare_client"
    ):
        source_id = str(getattr(client, "source_id", None) or "tushare")
    else:
        source_id = None
    return source_id


def inventory_provider(client: object) -> str:
    if isinstance(client, _TushareClient):
        source = client.source_id
    else:
        # A standalone row provider need not carry the SDK's source identifier.
        source = getattr(client, "source_id", "tushare")
    return source + "_futures"
