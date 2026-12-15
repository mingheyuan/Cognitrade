"""Source facts, evidence order and refusals on a private SQLite database."""

from collections.abc import Mapping
from copy import deepcopy
from unittest.mock import patch

import pytest

from research_system.market_data.contracts import canonical_hash
from research_system.market_data.dimension_contracts import DEFAULT_DIMENSION_REGISTRY
from research_system.market_data.repository import MarketDataRepository
from research_system.market_data.research_enrichment import persist_fact_revisions
from research_system.persistence.database import StrategyDatabase
from tests.market_data import test_research_enrichment
from tests.market_data.test_research_archive import LATER

source = test_research_enrichment.source


@pytest.mark.parametrize("value", [True, False, None, "", "  "])
def test_no_invalid_fact_replaces_the_source(
    source: tuple[StrategyDatabase, str, Mapping[str, object]],
    value: object,
) -> None:
    database, original_id, proposal = source
    with database.session() as session:
        repo = MarketDataRepository(session)
        result = persist_fact_revisions(
            repo,
            proposals=[{**proposal, "new_value": value}],
            registry=DEFAULT_DIMENSION_REGISTRY,
            job_id="offline",
            now=LATER,
        )
        assert result["revisions"] == []
        assert result["rejected"][0]["reason"] == "value_type_not_supported"
        assert (
            repo.require_snapshot(original_id).content_hash == proposal["snapshot_hash"]
        )


@pytest.mark.parametrize("value", [float("inf"), float("nan")])
def test_non_finite_value_fails_canonical_json_before_scalar_validation(
    source: tuple[StrategyDatabase, str, Mapping[str, object]],
    value: float,
) -> None:
    database, original_id, proposal = source
    with pytest.raises(ValueError):
        canonical_hash(value)
    with database.session() as session:
        result = persist_fact_revisions(
            MarketDataRepository(session),
            proposals=[{**proposal, "new_value": value}],
            registry=DEFAULT_DIMENSION_REGISTRY,
            job_id="offline",
            now=LATER,
        )
        assert result["revisions"] == []
        assert result["rejected"] == [
            {
                "snapshot_id": original_id,
                "field": "growth",
                "reason": "proposal_invalid",
                "error_type": "ValueError",
            }
        ]


def test_valid_fields_share_a_revision_and_duplicate_is_rejected(
    source: tuple[StrategyDatabase, str, Mapping[str, object]],
) -> None:
    database, original_id, proposal = source
    added = {
        **proposal,
        "field": "concentration",
        "old_exists": False,
        "old_value": None,
        "new_value": "40%",
    }
    with database.session() as session:
        repo = MarketDataRepository(session)
        previous = deepcopy(repo.require_snapshot(original_id).payload_json)
        result = persist_fact_revisions(
            repo,
            proposals=[proposal, added, proposal],
            registry=DEFAULT_DIMENSION_REGISTRY,
            allowed_snapshot_ids={original_id},
            job_id="offline",
            now=LATER,
        )
        assert len(result["revisions"]) == 1
        assert [r["reason"] for r in result["rejected"]] == ["duplicate_field_proposal"]
        row = repo.require_snapshot(result["revisions"][0]["snapshot_id"])
        manifest = row.query_manifest_json["research_enrichment"]
        assert row.payload_json["raw"]["growth"] == "25%"
        assert row.payload_json["raw"]["concentration"] == "40%"
        assert manifest["proposal_hash"] == canonical_hash(manifest["facts"])
        assert [fact["field"] for fact in manifest["facts"]] == [
            "growth",
            "concentration",
        ]
        assert repo.require_snapshot(original_id).payload_json == previous


def test_projection_mismatch_rolls_back_and_allows_the_next_revision(
    source: tuple[StrategyDatabase, str, Mapping[str, object]],
) -> None:
    database, original_id, proposal = source
    with database.session() as session:
        repo = MarketDataRepository(session)
        with patch(
            "research_system.market_data.research_enrichment.project_native_result",
            return_value={"data": {}},
        ):
            rejected = persist_fact_revisions(
                repo,
                proposals=[proposal],
                registry=DEFAULT_DIMENSION_REGISTRY,
                job_id="offline",
                now=LATER,
            )
        assert rejected["revisions"] == []
        assert rejected["rejected"][0]["reason"] == "native_projection_mismatch"
        assert (
            repo.require_snapshot(original_id).content_hash == proposal["snapshot_hash"]
        )
        recovered = persist_fact_revisions(
            repo,
            proposals=[proposal],
            registry=DEFAULT_DIMENSION_REGISTRY,
            job_id="offline",
            now=LATER,
        )
        assert len(recovered["revisions"]) == 1
        assert recovered["rejected"] == []
