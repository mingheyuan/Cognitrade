from __future__ import annotations

import sys
import unittest
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import requests
import pandas  # Load compiled dependencies outside the temporary sys.modules patch.

from research_system.adapters.vendors.provider_execution import classify_provider_exception
from research_system.adapters.vendors.tushare_client import (
    TushareClientError,
    create_tushare_client,
)


class TushareClientTests(unittest.TestCase):
    def proxy_client(self, token: str = "proxy-secret"):
        return create_tushare_client(token, endpoint="https://provider.example/", timeout=4, source_id="tushare_proxy")

    def session(self, *, status: int = 200, payload=None):
        session = MagicMock()
        session.__enter__.return_value = session
        session.post.return_value.status_code = status
        session.post.return_value.json.return_value = payload if payload is not None else {
            "code": 0, "data": {"fields": ["ts_code", "close"], "items": [["002371.SZ", 10.0]]}
        }
        return session

    def test_proxy_posts_to_root_and_returns_sdk_compatible_dataframe(self):
        session = self.session()
        with patch("requests.Session", return_value=session):
            frame = self.proxy_client().daily(ts_code="002371.SZ", fields="ts_code,close", limit=10, offset=20)
        self.assertEqual(frame.to_dict("records"), [{"ts_code": "002371.SZ", "close": 10.0}])
        self.assertFalse(session.trust_env)
        session.post.assert_called_once_with(
            "https://provider.example",
            json={"api_name": "daily", "token": "proxy-secret", "params": {"ts_code": "002371.SZ", "limit": 10, "offset": 20}, "fields": "ts_code,close"},
            timeout=4,
            allow_redirects=False,
        )

    def test_clients_keep_proxy_and_official_credentials_isolated(self):
        sdk_client = MagicMock()
        official_sdk = SimpleNamespace(pro_api=MagicMock(return_value=sdk_client), set_token=MagicMock())
        session = self.session()
        with patch.dict(sys.modules, {"tushare": official_sdk}), patch("requests.Session", return_value=session):
            proxy = self.proxy_client("third-party-only")
            official = create_tushare_client("official-only", timeout=7)
            proxy.query("daily", ts_code="002371.SZ")
            official.daily(ts_code="002371.SZ")
        official_sdk.pro_api.assert_called_once_with("official-only", timeout=7)
        official_sdk.set_token.assert_not_called()
        self.assertEqual(session.post.call_args.kwargs["json"]["token"], "third-party-only")
        sdk_client.query.assert_called_once_with("daily", fields="", ts_code="002371.SZ")
        self.assertNotIn("third-party-only", repr(proxy))
        self.assertNotIn("official-only", repr(official))

    def test_empty_result_is_preserved_for_caller_fallback(self):
        session = self.session(payload={"code": 0, "data": {"fields": ["trade_date"], "items": []}})
        with patch("requests.Session", return_value=session):
            frame = self.proxy_client().daily()
        self.assertTrue(frame.empty)
        self.assertEqual(list(frame.columns), ["trade_date"])

    def test_remote_errors_do_not_leak_tokens_and_remain_classifiable(self):
        cases = [
            (429, {"msg": "proxy-secret"}, TushareClientError, "rate_limited"),
            (403, {"msg": "proxy-secret"}, PermissionError, "provider_unavailable"),
            (200, {"code": -1, "msg": "proxy-secret unauthorized"}, PermissionError, "provider_unavailable"),
            (200, {"code": 2003, "msg": "proxy-secret nonexistent interface"}, TushareClientError, "provider_unavailable"),
            (200, {"code": 0, "data": {"fields": ["a"], "items": [[1, 2]]}}, TushareClientError, "parse_failed"),
            (302, {"msg": "proxy-secret"}, TushareClientError, "provider_unavailable"),
        ]
        for status, payload, exception_type, classification in cases:
            with self.subTest(status=status, exception_type=exception_type):
                with patch("requests.Session", return_value=self.session(status=status, payload=payload)):
                    with self.assertRaises(exception_type) as raised:
                        self.proxy_client().daily()
                self.assertNotIn("proxy-secret", str(raised.exception))
                self.assertEqual(classify_provider_exception(raised.exception), classification)

    def test_transport_timeout_is_bounded_and_sanitized(self):
        session = self.session()
        session.post.side_effect = requests.Timeout("request token=proxy-secret failed")
        with patch("requests.Session", return_value=session):
            with self.assertRaises(TimeoutError) as raised:
                self.proxy_client().daily()
        self.assertEqual(str(raised.exception), "tushare_proxy request timeout")

    def test_remaining_budget_updates_proxy_and_only_its_own_official_client(self):
        first, second, resized = MagicMock(), MagicMock(), MagicMock()
        sdk = SimpleNamespace(pro_api=MagicMock(side_effect=[first, second, resized]))
        session = self.session()
        with patch.dict(sys.modules, {"tushare": sdk}), patch("requests.Session", return_value=session):
            official = create_tushare_client("official-secret", timeout=15)
            other = create_tushare_client("other-secret", timeout=15)
            official.set_timeout(1.5)
            official.daily()
            other.daily()
            proxy = self.proxy_client()
            proxy.set_timeout(0.5)
            proxy.daily()
        self.assertEqual([call.kwargs["timeout"] for call in sdk.pro_api.call_args_list], [15, 15, 1.5])
        self.assertEqual(sdk.pro_api.call_args.args[0], "official-secret")
        first.query.assert_not_called()
        resized.query.assert_called_once_with("daily", fields="")
        second.query.assert_called_once_with("daily", fields="")
        self.assertEqual(session.post.call_args.kwargs["timeout"], 0.5)
        for invalid in (0, -1, float("inf"), float("nan")):
            with self.subTest(timeout=invalid), self.assertRaises(ValueError):
                proxy.set_timeout(invalid)

    def test_official_sdk_failure_is_sanitized(self):
        sdk = MagicMock()
        sdk.query.side_effect = Exception("token official-secret has no permission")
        with patch.dict(sys.modules, {"tushare": SimpleNamespace(pro_api=MagicMock(return_value=sdk))}):
            with self.assertRaises(PermissionError) as raised:
                create_tushare_client("official-secret").daily()
        self.assertEqual(str(raised.exception), "tushare permission denied")

    def test_invalid_endpoint_and_timeout_are_rejected_before_any_request(self):
        with patch("requests.Session") as session:
            for endpoint in ("http://provider.example", "https://user:secret@provider.example", "https://provider.example?token=secret", "https://provider.example#fragment"):
                with self.subTest(endpoint=endpoint), self.assertRaises(ValueError):
                    create_tushare_client("proxy-secret", endpoint=endpoint)
            for timeout in (0, -1, float("inf"), float("nan")):
                with self.subTest(timeout=timeout), self.assertRaises(ValueError):
                    create_tushare_client("proxy-secret", endpoint="https://provider.example", timeout=timeout)
        session.assert_not_called()


if __name__ == "__main__":
    unittest.main()
