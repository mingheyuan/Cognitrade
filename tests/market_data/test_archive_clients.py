"""One browser per archive worker when its configuration enables the source."""

from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from research_system.configuration.settings import Settings
from research_system.market_data.dimension_contracts import DEFAULT_DIMENSION_REGISTRY
from research_system.market_data.research_collection import recover_research_documents
from research_system.persistence.database import StrategyDatabase
from tests.market_data import test_archive_scopes

archive_db = test_archive_scopes.archive_db


@pytest.mark.parametrize(
    "external,enabled", [(True, None), (True, True), (False, True), (False, False)]
)
def test_one_client_per_worker_with_optional_browser(
    archive_db: StrategyDatabase, tmp_path: Path, external: bool, enabled: bool | None
) -> None:
    settings: SimpleNamespace | Settings
    if external:
        settings = SimpleNamespace(workspace_root=tmp_path)
        if enabled is not None:
            settings.browser_sources_enabled = enabled
    else:
        settings = Settings.from_env(tmp_path).model_copy(
            update={"browser_sources_enabled": enabled}
        )
    with (
        patch(
            "research_system.adapters.vendors.uzi_browser_adapter.UziBrowserAdapter"
        ) as browser,
        patch(
            "research_system.market_data.research_collection.ResearchArchiveCollector"
        ) as client,
    ):
        client.return_value.collect.return_value = {
            "status": "evidence_gap",
            "evidence": [],
            "attempts": [],
        }
        report = recover_research_documents(
            archive_db,
            job_id="job",
            settings=settings,
            registry=DEFAULT_DIMENSION_REGISTRY,
        )
    assert report["attempted"] == report["failed"] == 2
    client.assert_called_once()
    assert client.return_value.collect.call_count == 2
    if enabled:
        browser.assert_called_once_with(settings)
        assert client.call_args.kwargs["browser_adapter"] is browser.return_value
    else:
        browser.assert_not_called()
        assert client.call_args.kwargs["browser_adapter"] is None
