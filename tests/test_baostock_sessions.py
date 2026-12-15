"""Test session lifetime without opening a real BaoStock socket."""

from __future__ import annotations

from collections.abc import Iterator
from types import SimpleNamespace
from unittest.mock import Mock, patch

import pytest

from research_system.adapters.vendors import baostock_socket_safety as transport


@pytest.fixture(autouse=True)
def isolated_session() -> Iterator[None]:
    with patch.object(transport, "_SESSION_CLIENT", None), patch.object(transport, "_SESSION_SOCKET", None):
        yield


@pytest.mark.parametrize("failure", [TimeoutError("interrupted"), GeneratorExit(), KeyboardInterrupt()])
def test_failed_group_invalidates_login_and_releases_lock(failure: BaseException) -> None:
    client = Mock()
    client.login.return_value.error_code = "0"
    with patch.object(transport, "_IO_LOCK") as lock:
        with transport.baostock_session(client=client) as session:
            assert session is client
        with pytest.raises(type(failure)) as caught, transport.baostock_session(client=client):
            raise failure
        assert caught.value is failure
        client.login.assert_called_once()
        with transport.baostock_session(client=client) as session:
            assert session is client
        assert client.login.call_count == 2
        assert lock.release.call_count == 3


def test_failure_closes_current_socket_and_keeps_query_error(caplog: pytest.LogCaptureFixture) -> None:
    old, current = Mock(), Mock()
    current.close.side_effect = OSError("private")
    context = SimpleNamespace(default_socket=old)
    client = Mock()
    client.login.return_value.error_code = "0"
    modules = {"baostock": client, "baostock.common.context": context}
    failure = ConnectionError("query")

    def fail_query() -> None:
        context.default_socket = current
        raise failure

    with (
        patch.object(transport, "install_baostock_socket_safety"),
        patch.object(transport, "import_module", side_effect=modules.__getitem__),
        pytest.raises(ConnectionError) as caught,
        transport.baostock_session(),
    ):
        fail_query()
    assert caught.value is failure
    assert context.default_socket is None
    current.close.assert_called_once()
    old.close.assert_not_called()
    assert "baostock.close failed type=OSError" in caplog.text
    assert "private" not in caplog.text


def test_rejected_login_is_never_reused() -> None:
    client = Mock()
    client.login.side_effect = [Mock(error_code="1"), Mock(error_code="0")]
    with (
        pytest.raises(transport.BaoStockTransportError, match="login failed"),
        transport.baostock_session(client=client),
    ):
        pytest.fail("a rejected login cannot run a query")
    with transport.baostock_session(client=client) as session:
        assert session is client
    assert client.login.call_count == 2


def test_busy_session_does_not_release_another_callers_lock() -> None:
    client = Mock()
    with patch.object(transport, "_IO_LOCK") as lock:
        lock.acquire.return_value = False
        with pytest.raises(TimeoutError, match="busy"), transport.baostock_session(client=client):
            pytest.fail("the busy client was acquired")
        lock.release.assert_not_called()
        client.login.assert_not_called()


def test_missing_optional_sdk_is_visible(caplog: pytest.LogCaptureFixture) -> None:
    with patch.object(transport, "import_module", side_effect=ImportError("private")):
        assert transport.install_baostock_socket_safety() is False
    assert "baostock.sdk unavailable type=ImportError" in caplog.text
    assert "private" not in caplog.text
