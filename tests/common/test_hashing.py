"""Persisted digest contracts captured before extracting shared serialization."""

import hashlib
from datetime import date
from decimal import Decimal
from pathlib import Path
from unittest.mock import patch

import pytest

from research_system.adapters.vendors.uzi_hottrend_adapter import UziHotTrendAdapter
from research_system.common.hashing import (
    content_hash,
    file_sha256,
    is_plain_sha256,
    parse_sha256,
    stable_json,
)
from research_system.market_data.research_suggestions import require_suggestion_hash


def test_exact_strategy_bytes_and_digest() -> None:
    payload = {
        "名称": "指数😀",
        "as_of": date(2026, 11, 30),
        "x": [None, True, Decimal("0.0100"), {"b": 2, "a": 1}],
    }
    expected = '{"as_of":"2026-11-30","x":[null,true,"0.0100",{"a":1,"b":2}],"名称":"指数😀"}'
    assert stable_json(payload) == expected
    assert content_hash(payload) == "d6fd936fdce33fcd43da17642149133a02466350df186ff5cfa06e6635eb19df"
    assert content_hash(dict(reversed(payload.items()))) == content_hash(payload)


def test_existing_nonfinite_tokens_are_part_of_the_identity() -> None:
    payload = [float("nan"), float("inf"), -float("inf")]
    assert stable_json(payload) == "[NaN,Infinity,-Infinity]"
    assert content_hash(payload) == "b1ec71618b1e885b866bc52473ebb29432cd8babf979d53a05c12053c0f1a9c9"


@pytest.mark.parametrize("size", [0, 1, 1048575, 1048576, 1048577, 2097203])
def test_file_digest_reads_all_chunks(tmp_path: Path, size: int) -> None:
    path = tmp_path / "index"
    raw = b"x" * size
    path.write_bytes(raw)
    assert file_sha256(path) == hashlib.sha256(raw).hexdigest()


def test_missing_file_is_reported(tmp_path: Path) -> None:
    with pytest.raises(FileNotFoundError):
        file_sha256(tmp_path / "missing")


@pytest.mark.parametrize("value", [None, True, "", "1,234%", "A" * 64, "f" * 63, "a" * 64 + "\n"])
def test_optional_and_required_hash_fields(value: object) -> None:
    assert not is_plain_sha256(value)
    assert parse_sha256(value) is None
    with pytest.raises(ValueError, match="input_hash_mismatch"):
        require_suggestion_hash(value)


def test_profile_receipts_require_plain_strings() -> None:
    class Digest(str):
        pass

    value = "0123456789abcdef" * 4
    assert is_plain_sha256(value)
    assert not is_plain_sha256(Digest(value))
    assert require_suggestion_hash(Digest(value)) == value
    assert parse_sha256(value) == value


def test_hottrend_reads_only_the_mock_json_response() -> None:
    with patch("research_system.adapters.vendors.uzi_hottrend_adapter.requests.get") as get:
        get.return_value.json.return_value = {}
        result = UziHotTrendAdapter().get_mentions(name="样本")
    assert get.call_count == 6
    assert get.return_value.raise_for_status.call_count == 6
    assert all(row["status"] == "available" for row in result["source_trace"])
