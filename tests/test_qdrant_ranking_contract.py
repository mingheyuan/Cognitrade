from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import Mock, patch

import pytest

from research_system.adapters.storage.qdrant_adapter import QdrantAdapter
from research_system.configuration import Settings
from research_system.services.memory.layers import MemoryRetrievalBackend


@pytest.fixture
def client() -> Mock:
    client = Mock()
    client.get_collections.return_value.collections = [SimpleNamespace(name="test")]
    client.get_collection.return_value = SimpleNamespace(
        config=SimpleNamespace(params=SimpleNamespace(vectors=SimpleNamespace(size=4)))
    )
    client.query_points.return_value = SimpleNamespace(points=[])
    client.scroll.return_value = ([], None)
    return client


@pytest.fixture
def adapter(client: Mock) -> QdrantAdapter:
    settings = Mock(
        spec=Settings,
        qdrant_url=None,
        qdrant_collection_name="test",
        embedding_dimensions=4,
        qdrant_hybrid_candidate_limit=10,
        qdrant_vector_weight=0.55,
        qdrant_lexical_weight=0.45,
    )
    with patch.object(QdrantAdapter, "_build_client", return_value=client):
        return QdrantAdapter(settings)


def test_duplicate_vector_result_and_memory_filter_use_original_identity(
    adapter: QdrantAdapter, client: Mock
) -> None:
    first = SimpleNamespace(
        id="x", score=1.0, payload={"artifact_id": "identity", "content": "first"}
    )
    duplicate = SimpleNamespace(
        id="y", score=0.2, payload={"artifact_id": "identity", "content": "second"}
    )
    client.query_points.return_value = SimpleNamespace(points=[first, duplicate])
    client.scroll.return_value = (
        [
            SimpleNamespace(
                id="z", payload={"memory_id": "identity", "content": "cash flow"}
            )
        ],
        None,
    )
    backend: MemoryRetrievalBackend = adapter
    hits = backend.search_memory(query_text="cash", top_k=1)
    assert len(hits) == 1
    assert hits[0]["id"] == "y"
    assert hits[0]["payload"] == duplicate.payload
    assert hits[0]["score"] == pytest.approx(0.55 / 62 + 0.45 / 61 + 0.05)
    assert hits[0]["matched_terms"] == ["cash"]
    assert (
        client.scroll.call_args.kwargs["scroll_filter"]
        == client.query_points.call_args.kwargs["query_filter"]
    )
    client.delete_collection.assert_not_called()
    client.create_collection.assert_not_called()


def test_lexical_only_record_retains_absent_vector_score(
    adapter: QdrantAdapter, client: Mock
) -> None:
    client.scroll.return_value = SimpleNamespace(
        points=[SimpleNamespace(id="abc", payload={"content": "经营现金流"})]
    )
    result = adapter.search(query_text="现金", top_k=1)
    assert result[0]["id"] == "abc"
    assert result[0]["matched_terms"] == ["现金"]
    assert result[0]["vector_score"] is None
    assert result[0]["score"] == pytest.approx(0.45 / 61 + 0.05)


def test_empty_scroll_never_adds_lexical_evidence(
    adapter: QdrantAdapter, client: Mock
) -> None:
    client.query_points.return_value = SimpleNamespace(
        points=[SimpleNamespace(id=51, score=0.0, payload=None)]
    )
    client.scroll.return_value = (None, None)
    result = adapter.search(query_text="risk")
    assert result == [
        {
            "id": 51,
            "score": 0.55 * (1.0 / 61),
            "payload": {},
            "vector_score": 0.0,
            "lexical_score": None,
            "matched_terms": [],
        }
    ]


def test_clients_with_the_older_filter_name_keep_the_request(
    adapter: QdrantAdapter, client: Mock
) -> None:
    client.scroll.side_effect = [
        TypeError("unexpected keyword 'scroll_filter'"),
        ([], None),
    ]
    assert (
        adapter.search(query_text="risk", metadata_filters={"symbol": "000001"}) == []
    )
    first, second = client.scroll.call_args_list
    args = dict(first.kwargs)
    args["query_filter"] = args.pop("scroll_filter")
    assert args == second.kwargs
