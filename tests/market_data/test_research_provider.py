"""Provider access is checked only for active proposal groups."""

from pathlib import Path
from threading import Event
from types import SimpleNamespace
from typing import Protocol
from unittest.mock import patch

import pytest

from research_system.configuration.settings import Settings
from research_system.market_data import research_enrichment
from research_system.runtime.providers.provider_registry import ProviderRegistry


class _Propose(Protocol):
    def __call__(
        self,
        provider: object,
        *,
        group_label: str,
        dimensions: tuple[str, str],
        inputs: dict[str, object],
        deadline_at: float | None,
        cancellation: Event,
    ) -> object: ...


def _request(provider: object, cancellation: Event) -> object:
    propose: _Propose = research_enrichment.request_fact_proposals
    return propose(
        provider,
        group_label="B · Industry-Events",
        dimensions=("7_industry", "15_events"),
        inputs={},
        deadline_at=None,
        cancellation=cancellation,
    )


@pytest.mark.parametrize("enabled", [True, False])
def test_registered_provider_respects_local_configuration(
    tmp_path: Path, enabled: bool
) -> None:
    settings = Settings(
        provider_policy_path=tmp_path / "policy",
        data_sources_path=tmp_path / "sources",
        mcp_servers_path=tmp_path / "servers",
        workspace_root=tmp_path,
        runs_root=tmp_path / "runs",
        reports_root=tmp_path / "reports",
        memory_root=tmp_path / "memory",
        config_root=tmp_path / "config",
        domain_packs_root=tmp_path / "packs",
        codex_enabled=enabled,
    )
    provider = ProviderRegistry(settings).default()
    with patch(
        "research_system.market_data.research_enrichment.parse_uzi_structured",
        return_value={},
    ) as parse:
        result = _request(provider, Event())
    if enabled:
        parse.assert_called_once()
        assert parse.call_args.args == (provider,)
    else:
        parse.assert_not_called()
        assert result == {"status": "provider_unavailable", "proposals": []}


@pytest.mark.parametrize(
    ("provider", "calls"),
    [(None, 0), (SimpleNamespace(available=False), 0), (SimpleNamespace(parse=dict), 1)],
)
def test_optional_availability_for_external_parsers(provider: object, calls: int) -> None:
    with patch(
        "research_system.market_data.research_enrichment.parse_uzi_structured",
        return_value={},
    ) as parse:
        _request(provider, Event())
    assert parse.call_count == calls


def test_cancellation_precedes_reading_availability() -> None:
    class External:
        @property
        def available(self) -> bool:
            pytest.fail("a cancelled job must not access the provider")

    cancelled = Event()
    cancelled.set()
    assert _request(External(), cancelled) == {"status": "cancelled", "proposals": []}
