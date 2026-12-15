"""Adapter configuration is shared with the runtime without bootstrapping it."""

import os
import subprocess
import sys
from pathlib import Path
from unittest.mock import patch

from research_system.adapters.vendors import VendorProviderRegistry
from research_system.adapters.vendors.disclosure_cache import disclosure_cache_directory
from research_system.configuration import Settings
from research_system.runtime.platform import settings as platform


def test_registry_configuration_does_not_bootstrap_runtime() -> None:
    statement = (
        "import sys\n"
        "from research_system.adapters.vendors import VendorProviderRegistry\n"
        "assert 'research_system.runtime' not in sys.modules\n"
    )
    subprocess.run([sys.executable, "-c", statement], check=True)


def test_provider_policy_uses_shared_configuration(tmp_path: Path) -> None:
    with patch.dict(os.environ, {"COGNITRADE_PROVIDERS_MARKET": "fixture"}, clear=True):
        settings = Settings.from_env(tmp_path)
    registry = VendorProviderRegistry(settings)
    assert registry.settings is settings
    assert platform.Settings is Settings
    assert registry.settings.provider_policy_overrides["market"] == "fixture"


def test_local_cache_uses_runtime_workspace_setting(tmp_path: Path) -> None:
    with patch.dict(os.environ, {}, clear=True):
        settings = Settings.from_env(tmp_path)
        with patch.object(platform.Settings, "from_env", return_value=settings) as load:
            directory = disclosure_cache_directory("cninfo_disclosures")
    load.assert_called_once_with()
    assert directory == tmp_path / "workspace" / "cache" / "cninfo_disclosures"
    assert directory.is_dir()
