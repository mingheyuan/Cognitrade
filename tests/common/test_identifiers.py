"""Schema factories and runtime callers share one Crockford ULID generator."""

from unittest.mock import patch

from research_system.common.identifiers import generate_ulid
from research_system.runtime.core import id_utils
from research_system.schemas.artifacts import ArtifactRecord
from research_system.schemas.protocol import RequestEnvelope


def test_id_factories_use_the_shared_implementation() -> None:
    assert id_utils.generate_ulid is generate_ulid
    assert ArtifactRecord.model_fields["artifact_id"].default_factory is generate_ulid
    assert RequestEnvelope.model_fields["request_id"].default_factory is generate_ulid


def test_ulid_uses_milliseconds_and_eighty_random_bits() -> None:
    with (
        patch("time.time", return_value=1.024),
        patch("secrets.randbits", return_value=31) as randomness,
    ):
        value = generate_ulid()
    assert value == "0000000100" + "000000000000000Z"
    randomness.assert_called_once_with(80)
