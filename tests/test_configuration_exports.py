"""Settings are independent of workspace setup and shared by both import paths."""

import os
from pathlib import Path
from unittest.mock import patch

import pytest

from research_system import configuration
from research_system.runtime.config import settings_env
from research_system.runtime.platform import settings as platform


def test_same_configuration_objects() -> None:
    assert platform.Settings is configuration.Settings
    assert settings_env.load_settings_env_values is configuration.load_settings_env_values
    assert settings_env.build_settings_kwargs is configuration.build_settings_kwargs
    assert settings_env.build_settings_from_env is configuration.build_settings_from_env


def test_explicit_environment_precedes_dotenv_without_creating_workspace(tmp_path: Path) -> None:
    (tmp_path / ".env").write_text(
        "CODEX_MODEL=dotenv\nCODEX_REASONING_EFFORT=high\nTAVILY_API_KEY=fixture\n",
        encoding="utf-8",
    )
    with patch.dict(os.environ, {"CODEX_MODEL": "process"}, clear=True):
        settings = configuration.Settings.from_env(tmp_path)
        settings.validate()
        assert os.environ["TAVILY_API_KEY"] == "fixture"
    assert settings.default_model == "process"
    assert settings.codex_reasoning_effort == "high"
    assert settings.config_root == tmp_path / "workspace" / "config"
    assert not settings.workspace_root.exists()


@pytest.mark.parametrize(
    ("payload", "message"),
    [
        ("[]", "DOMAIN_PACK_TRUSTED_DIGESTS must be a JSON object"),
        ('{"demo":2}', "DOMAIN_PACK_TRUSTED_DIGESTS.demo must be a digest string or list"),
    ],
)
def test_digest_boundary_reports_configuration_key(tmp_path: Path, payload: str, message: str) -> None:
    with pytest.raises(ValueError) as error:
        configuration.build_settings_kwargs(tmp_path, {"DOMAIN_PACK_TRUSTED_DIGESTS": payload})
    assert str(error.value) == message


def test_validation_reports_first_problem_in_original_order(tmp_path: Path) -> None:
    env = {"CODEX_MODEL": "", "UZI_LLM_MAX_CONCURRENCY": "0", "TOOL_RESOURCE_LEASE_BACKEND": "redis"}
    with patch.dict(os.environ, env, clear=True):
        settings = configuration.Settings.from_env(tmp_path)
    with pytest.raises(ValueError, match=r"^default_model must be configured$"):
        settings.validate()
    settings.default_model = "fixture"
    with pytest.raises(ValueError, match=r"^uzi_llm_max_concurrency must be positive$"):
        settings.validate()
