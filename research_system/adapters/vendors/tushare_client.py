from __future__ import annotations

import math
import re
from functools import partial
from importlib import import_module
from typing import Any
from urllib.parse import urlsplit


DEFAULT_TUSHARE_PROXY_URL = "https://tuaremax.top"
DEFAULT_TUSHARE_TIMEOUT_SECONDS = 15.0


class TushareClientError(RuntimeError):
    """A sanitized transport/API failure that provider fallback can record."""


def validate_tushare_endpoint(endpoint: str) -> str:
    """Keep credentials in the POST body and never follow an endpoint redirect."""

    normalized = str(endpoint or "").strip().rstrip("/")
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


def _safe_error(source_id: str, message: str, *, code: Any = None) -> Exception:
    lowered = message.lower()
    if any(value in lowered for value in ("429", "rate limit", "too many", "频次", "每分钟", "最多访问")):
        return TushareClientError(f"{source_id} rate limit")
    if any(value in lowered for value in ("permission", "unauthorized", "forbidden", "无权限", "没有权限", "没有接口", "token", "认证")):
        return PermissionError(f"{source_id} permission denied")
    if any(value in lowered for value in ("timeout", "timed out")):
        return TimeoutError(f"{source_id} request timeout")
    if any(value in lowered for value in ("json", "parse", "schema", "decode")):
        return TushareClientError(f"{source_id} invalid response schema")
    # Do not include remote messages, request URLs or arbitrary codes: third-party
    # error responses can echo credentials and query payloads.
    suffix = f" (code {code})" if isinstance(code, int) and not isinstance(code, bool) else ""
    return TushareClientError(f"{source_id} API request failed{suffix}")


class _TushareClient:
    def __init__(self, token: str, *, endpoint: str | None, timeout: float, source_id: str) -> None:
        self.__token = token
        self.endpoint = endpoint
        self.timeout = timeout
        self.source_id = source_id
        self.__sdk_client = None
        if endpoint is None:
            # Passing an explicit token isolates this client. Never call set_token:
            # it writes shared SDK state and can mix proxy and official credentials.
            try:
                self.__sdk_client = import_module("tushare").pro_api(token, timeout=timeout)
            except Exception as exc:
                raise _safe_error(source_id, str(exc)) from None

    def __getattr__(self, name: str):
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
            try:
                replacement = import_module("tushare").pro_api(self.__token, timeout=timeout)
            except Exception as exc:
                raise _safe_error(self.source_id, str(exc)) from None
            self.__sdk_client = replacement
        self.timeout = timeout

    def query(self, api_name: str, fields: str = "", **params: Any):
        if not re.fullmatch(r"[a-z][a-z0-9_]*", api_name):
            raise ValueError("invalid tushare API name")
        if self.endpoint is None:
            try:
                return self.__sdk_client.query(api_name, fields=fields, **params)
            except Exception as exc:
                raise _safe_error(self.source_id, str(exc)) from None
        return self._query_proxy(api_name, fields=fields, params=params)

    def _query_proxy(self, api_name: str, *, fields: str, params: dict[str, Any]):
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
        if not isinstance(payload, dict):
            raise TushareClientError(f"{self.source_id} invalid response schema")
        if payload.get("code") != 0:
            raise _safe_error(self.source_id, str(payload.get("msg") or ""), code=payload.get("code")) from None
        data = payload.get("data")
        if not isinstance(data, dict) or not isinstance(data.get("fields"), list) or not isinstance(data.get("items"), list):
            raise TushareClientError(f"{self.source_id} invalid response schema")
        columns, rows = data["fields"], data["items"]
        if not all(isinstance(column, str) for column in columns) or not all(
            isinstance(row, (list, tuple)) and len(row) == len(columns) for row in rows
        ):
            raise TushareClientError(f"{self.source_id} invalid response schema")
        return import_module("pandas").DataFrame(rows, columns=columns)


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

    normalized_token = str(token or "").strip()
    if not normalized_token:
        raise ValueError("tushare token is required")
    if not math.isfinite(timeout) or timeout <= 0:
        raise ValueError("tushare timeout must be positive and finite")
    if not re.fullmatch(r"[a-z][a-z0-9_]*", source_id):
        raise ValueError("invalid tushare source id")
    return _TushareClient(
        normalized_token,
        endpoint=validate_tushare_endpoint(endpoint) if endpoint is not None else None,
        timeout=timeout,
        source_id=source_id,
    )


__all__ = ["create_tushare_client", "TushareClientError", "validate_tushare_endpoint"]
