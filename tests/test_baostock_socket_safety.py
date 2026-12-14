from __future__ import annotations

import unittest
from importlib import import_module
from unittest.mock import Mock, patch

from research_system.adapters.vendors.baostock_socket_safety import (
    BaoStockTransportError,
    _receive_response,
    install_baostock_socket_safety,
)


class _ClosedPeerSocket:
    def __init__(self) -> None:
        self.recv_calls = 0

    def recv(self, _size: int) -> bytes:
        self.recv_calls += 1
        return b""


class BaoStockSocketSafetyTests(unittest.TestCase):
    def test_peer_eof_raises_after_one_recv_instead_of_spinning(self) -> None:
        sock = _ClosedPeerSocket()

        with self.assertRaisesRegex(BaoStockTransportError, "closed"):
            _receive_response(sock)

        self.assertEqual(sock.recv_calls, 1)

    def test_install_is_idempotent_and_updates_timeout(self) -> None:
        self.assertTrue(install_baostock_socket_safety(timeout_seconds=3))
        self.assertTrue(install_baostock_socket_safety(timeout_seconds=7))

        from baostock.util import socketutil

        self.assertEqual(
            socketutil._cognitrade_socket_safety["timeout_seconds"],
            7,
        )

    def test_connect_supports_legacy_and_api_key_sdk_calls(self) -> None:
        self.assertTrue(install_baostock_socket_safety(timeout_seconds=3))
        socketutil = import_module("baostock.util.socketutil")
        context = import_module("baostock.common.context")
        constants = import_module("baostock.common.contants")
        calls = (
            ((), {}, "public.test"),
            (("0",), {}, "public.test"),
            (("bs-test-key",), {}, "vip.test"),
            ((), {"api_key": "bs-test-key"}, "vip.test"),
        )
        for args, kwargs, expected_host in calls:
            with self.subTest(args=args, kwargs=kwargs):
                sock = Mock()
                with (
                    patch.object(context, "default_socket", None, create=True),
                    patch.object(constants, "BAOSTOCK_SERVER_IP", "public.test"),
                    patch.object(constants, "BAOSTOCK_VIP_SERVER_IP", "vip.test", create=True),
                    patch(
                        "research_system.adapters.vendors.baostock_socket_safety.socket.socket",
                        return_value=sock,
                    ),
                ):
                    socketutil.SocketUtil().connect(*args, **kwargs)
                    sock.connect.assert_called_once_with(
                        (expected_host, constants.BAOSTOCK_SERVER_PORT)
                    )
                    sock.settimeout.assert_called_once_with(3.0)
                    self.assertIs(context.default_socket, sock)


if __name__ == "__main__":
    unittest.main()
