from __future__ import annotations

import logging
import socket
import zlib
from collections.abc import Iterator
from contextlib import contextmanager
from importlib import import_module
from threading import RLock
from typing import Any, Protocol, cast

_LOGGER = logging.getLogger(__name__)
DEFAULT_BAOSTOCK_SOCKET_TIMEOUT_SECONDS = 15.0
_MAX_RESPONSE_BYTES = 64 * 1024 * 1024
_MESSAGE_TERMINATOR = b"<![CDATA[]]>\n"
_PATCH_LOCK = RLock()
_IO_LOCK = RLock()
_SESSION_CLIENT: Any = None
_SESSION_SOCKET: Any = None


class _SessionContext(Protocol):
    default_socket: socket.socket | None


class BaoStockTransportError(ConnectionError):
    """BaoStock's socket protocol ended before a complete response arrived."""


@contextmanager
def baostock_session(*, client: Any = None, lock_timeout_seconds: float = 30.0) -> Iterator[Any]:
    """Reuse one authenticated SDK socket and serialize complete query groups.

    BaoStock has process-global connection state. Locking individual send/recv
    operations alone still lets another adapter log out between result pages.
    A failed socket is replaced on the next explicit call, never by a read path.
    """
    global _SESSION_CLIENT, _SESSION_SOCKET
    injected = client is not None
    if not injected:
        install_baostock_socket_safety()
        client = import_module("baostock")
    if not _IO_LOCK.acquire(timeout=lock_timeout_seconds):
        raise TimeoutError("baostock session is busy")
    context = None
    completed = False
    try:
        if not injected:
            context = cast(_SessionContext, import_module("baostock.common.context"))
        # BaoStock creates default_socket lazily on the first login.
        current_socket = getattr(context, "default_socket", None) if context else None
        needs_login = _SESSION_CLIENT is not client or (
            not injected
            and (current_socket is None or current_socket is not _SESSION_SOCKET)
        )
        if needs_login:
            result = client.login()
            if str(getattr(result, "error_code", "")) != "0":
                raise BaoStockTransportError("baostock login failed")
            _SESSION_CLIENT = client
            _SESSION_SOCKET = (
                getattr(context, "default_socket", None) if context else None
            )
        yield client
        completed = True
    finally:
        try:
            if not completed:
                _discard_session(context)
        finally:
            _IO_LOCK.release()


def _discard_session(context: _SessionContext | None) -> None:
    global _SESSION_CLIENT, _SESSION_SOCKET
    _SESSION_CLIENT = _SESSION_SOCKET = None
    if context is not None:
        current_socket = getattr(context, "default_socket", None)
        if current_socket is not None:
            _close_socket(current_socket)
            context.default_socket = None


def _close_socket(sock: Any) -> None:
    try:
        sock.close()
    except (AttributeError, OSError) as exc:
        # The SDK may already have closed the failed transport. Preserve the query error.
        _LOGGER.warning("baostock.close failed type=%s", type(exc).__name__)


def receive_response(sock: Any) -> bytes:
    response = bytearray()
    while not response.endswith(_MESSAGE_TERMINATOR):
        chunk = sock.recv(8192)
        if not chunk:
            # baostock 0.9.3 omits this EOF check and repeatedly appends b""
            # forever after the peer closes a connection.
            raise BaoStockTransportError(
                "baostock connection closed before the response terminator"
            )
        response.extend(chunk)
        if len(response) > _MAX_RESPONSE_BYTES:
            raise BaoStockTransportError("baostock response exceeded the safety limit")
    return bytes(response)


def _decode_response(response: bytes, constants: Any) -> str:
    header_length = int(constants.MESSAGE_HEADER_LENGTH)
    if len(response) < header_length:
        raise BaoStockTransportError("baostock returned an incomplete response header")
    header = response[:header_length].decode()
    header_parts = header.split(constants.MESSAGE_SPLIT)
    if len(header_parts) < 3:
        raise BaoStockTransportError("baostock returned an invalid response header")
    if header_parts[1] not in constants.COMPRESSED_MESSAGE_TYPE_TUPLE:
        return response.decode()
    body_length = int(header_parts[2])
    body = response[header_length : header_length + body_length]
    return header + zlib.decompress(body).decode()


def install_baostock_socket_safety(
    *,
    timeout_seconds: float = DEFAULT_BAOSTOCK_SOCKET_TIMEOUT_SECONDS,
) -> bool:
    """Install bounded, EOF-aware transport functions into baostock.

    UZI's provider and Cognitrade's direct adapters continue to call the
    original ``baostock`` API.  This only repairs the third-party socket
    transport boundary, whose upstream ``recv`` loop otherwise spins forever
    when the server closes a connection without its proprietary terminator.
    """

    timeout = float(timeout_seconds)
    if timeout <= 0:
        raise ValueError("baostock socket timeout must be positive")
    try:
        # The SDK module is patched in place, including attributes created only by this installer.
        socketutil: Any = import_module("baostock.util.socketutil")
        context = cast(_SessionContext, import_module("baostock.common.context"))
        constants = import_module("baostock.common.contants")
    except ImportError as exc:
        # The optional SDK may be absent when another provider is selected.
        _LOGGER.warning("baostock.sdk unavailable type=%s", type(exc).__name__)
        return False

    with _PATCH_LOCK:
        existing = getattr(socketutil, "_cognitrade_socket_safety", None)
        if isinstance(existing, dict):
            existing["timeout_seconds"] = timeout
            return True

        state = {"timeout_seconds": timeout}
        original_connect = socketutil.SocketUtil.connect
        original_send_msg = socketutil.send_msg

        def safe_connect(_self: Any, api_key: str = "0") -> None:
            with _IO_LOCK:
                previous = getattr(context, "default_socket", None)
                if previous is not None:
                    _close_socket(previous)
                current = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
                current.settimeout(float(state["timeout_seconds"]))
                try:
                    # SDK 0.9.4 passes api_key; older releases call without it.
                    server = (
                        constants.BAOSTOCK_VIP_SERVER_IP
                        if api_key.startswith("bs-")
                        else constants.BAOSTOCK_SERVER_IP
                    )
                    current.connect(
                        (server, constants.BAOSTOCK_SERVER_PORT)
                    )
                except OSError as exc:
                    _close_socket(current)
                    context.default_socket = None
                    raise BaoStockTransportError("baostock connection failed") from exc
                context.default_socket = current

        def safe_send_msg(message: str) -> str:
            with _IO_LOCK:
                current = getattr(context, "default_socket", None)
                if current is None:
                    raise BaoStockTransportError("baostock is not connected")
                try:
                    current.settimeout(float(state["timeout_seconds"]))
                    current.sendall((str(message) + "\n").encode("utf-8"))
                    response = receive_response(current)
                    return _decode_response(response, constants)
                except (
                    BaoStockTransportError,
                    OSError,
                    UnicodeError,
                    ValueError,
                    zlib.error,
                ):
                    if getattr(context, "default_socket", None) is current:
                        context.default_socket = None
                    _close_socket(current)
                    raise

        socketutil.SocketUtil.connect = safe_connect
        socketutil.send_msg = safe_send_msg
        socketutil._cognitrade_socket_safety = state
        socketutil._cognitrade_original_connect = original_connect
        socketutil._cognitrade_original_send_msg = original_send_msg
        return True


__all__ = [
    "DEFAULT_BAOSTOCK_SOCKET_TIMEOUT_SECONDS",
    "BaoStockTransportError",
    "baostock_session",
    "install_baostock_socket_safety",
    "receive_response",
]
