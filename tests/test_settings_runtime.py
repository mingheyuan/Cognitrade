from __future__ import annotations

import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from research_system.runtime.platform.settings import Settings, ensure_workspace_layout


class SettingsRuntimeTests(unittest.TestCase):
    def test_credentials_are_not_in_settings_repr(self) -> None:
        secrets = {
            "tushare_token": "test-only-tushare-secret",
            "tushare_proxy_token": "test-only-proxy-secret",
            "mx_api_key": "test-only-mx-secret",
            "qdrant_api_key": "test-only-vector-secret",
            "xueqiu_cookie": "test-only-cookie-secret",
            "tool_resource_lease_redis_url": "redis://user:test-only-redis-secret@localhost/0",
            "cognitrade_database_url": "postgresql://user:test-only-database-secret@localhost/db",
        }
        # Construct without loading .env: assertion failures must never carry
        # the developer's real credentials into test logs.
        settings = Settings.model_construct(**secrets)
        for representation in (repr(settings), str(settings)):
            for value in secrets.values():
                self.assertNotIn(value, representation)
        for key, value in secrets.items():
            self.assertEqual(getattr(settings, key), value)

    def test_tushare_endpoints_use_separate_environment_credentials(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir, patch.dict("os.environ", {}, clear=True):
            root = Path(temp_dir)
            (root / ".env").write_text(
                "TUSHARE_TOKEN=official-only\n"
                "TUSHARE_PROXY_TOKEN=proxy-only\n"
                "TUSHARE_PROXY_URL=https://provider.example\n"
                "TUSHARE_REQUEST_TIMEOUT_SECONDS=6.5\n",
                encoding="utf-8",
            )
            settings = Settings.from_env(root)
            settings.validate()
        self.assertEqual(settings.tushare_token, "official-only")
        self.assertEqual(settings.tushare_proxy_token, "proxy-only")
        self.assertEqual(settings.tushare_proxy_url, "https://provider.example")
        self.assertEqual(settings.tushare_request_timeout_seconds, 6.5)

    def test_proxy_credential_never_falls_back_to_official_credential(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir, patch.dict("os.environ", {"TUSHARE_TOKEN": "official-only"}, clear=True):
            settings = Settings.from_env(Path(temp_dir))
        self.assertIsNone(settings.tushare_proxy_token)
        self.assertEqual(settings.tushare_proxy_url, "https://tuaremax.top")

    def test_tushare_endpoint_and_timeout_validation(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir, patch.dict("os.environ", {}, clear=True):
            settings = Settings.from_env(Path(temp_dir))
            for url in ("http://provider.example", "https://user:secret@provider.example", "https://provider.example?token=secret"):
                with self.subTest(url=url), self.assertRaisesRegex(ValueError, "tushare_proxy_url"):
                    settings.model_copy(update={"tushare_proxy_url": url}).validate()
            for timeout in (0, float("inf"), float("nan")):
                with self.subTest(timeout=timeout), self.assertRaisesRegex(ValueError, "tushare_request_timeout_seconds"):
                    settings.model_copy(update={"tushare_request_timeout_seconds": timeout}).validate()

    def test_ensure_workspace_layout_seeds_templates_from_explicit_root(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            template_root = root / "templates"
            for relative_path, content in {
                "workspace/config/provider_policy.yml": "provider: seeded\n",
                "workspace/config/data_sources.yml": "sources: seeded\n",
                "workspace/config/mcp_servers.yml": "servers: seeded\n",
            }.items():
                path = template_root / relative_path
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text(content, encoding="utf-8")

            settings = Settings.from_env(root)
            ensure_workspace_layout(settings, template_root=template_root)

            self.assertTrue(settings.runs_root.is_dir())
            self.assertTrue(settings.reports_root.is_dir())
            self.assertTrue((settings.memory_root / "exports").is_dir())
            self.assertEqual(settings.mcp_servers_path.read_text(encoding="utf-8"), "servers: seeded\n")

    def test_settings_from_env_preserves_workspace_defaults(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir, patch.dict("os.environ", {}, clear=True):
            root = Path(temp_dir)
            (root / ".env").write_text(
                "CODEX_MODEL=test-model\n"
                "CODEX_REASONING_EFFORT=xhigh\n"
                "UZI_LLM_REQUEST_TIMEOUT_SECONDS=360\n"
                "COGNITRADE_BAOSTOCK_SOCKET_TIMEOUT_SECONDS=9\n"
                "COGNITRADE_FUND_HOLDING_REPORT_MAX_AUTO_RETRIES=4\n"
                "COGNITRADE_STRATEGY_BACKFILL_BATCH_TIMEOUT_SECONDS=28800\n",
                encoding="utf-8",
            )

            settings = Settings.from_env(root)
            resolved_root = root.resolve()

            self.assertEqual(settings.default_model, "test-model")
            self.assertEqual(settings.codex_reasoning_effort, "xhigh")
            self.assertEqual(settings.provider_name, "codex")
            self.assertEqual(settings.uzi_llm_request_timeout_seconds, 360)
            self.assertEqual(settings.baostock_socket_timeout_seconds, 9)
            self.assertEqual(settings.fund_holding_report_max_auto_retries, 4)
            self.assertEqual(settings.strategy_backfill_batch_timeout_seconds, 28800)
            self.assertFalse(settings.market_data_auto_collection_enabled)
            self.assertEqual(settings.market_data_collection_concurrency, 5)
            self.assertEqual(settings.fund_holding_report_concurrency, 2)
            self.assertEqual(settings.workspace_root, resolved_root / "workspace")
            self.assertEqual(settings.config_root, resolved_root / "workspace" / "config")

    def test_market_data_collection_concurrency_is_limited_to_five(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            settings = Settings.from_env(Path(temp_dir)).model_copy(
                update={"market_data_collection_concurrency": 6}
            )
            with self.assertRaisesRegex(ValueError, "between 1 and 5"):
                settings.validate()


if __name__ == "__main__":
    unittest.main()
