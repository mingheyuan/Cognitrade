"""Shallow reads of optional, unversioned fields in stored JSON and provider payloads."""

from __future__ import annotations

from collections.abc import Callable, Iterable, Iterator, Mapping
from typing import Any, TypeVar, cast, overload

_T = TypeVar("_T")


@overload
def parse_record(value: Mapping[str, _T] | None) -> dict[str, _T]: ...


@overload
def parse_record(value: object) -> dict[str, object]: ...


def parse_record(value: object) -> dict[str, _T] | dict[str, object]:
    """Legacy empty fields are absent. Keep pair iteration and dict's errors for populated fields."""
    return (
        dict(cast(Mapping[str, object] | Iterable[tuple[str, object]], value))
        if value
        else {}
    )


@overload
def parse_values(value: Iterable[_T] | None) -> list[_T]: ...


@overload
def parse_values(value: object) -> list[object]: ...


def parse_values(value: object) -> list[_T] | list[object]:
    """Copy in source order, including null rows and duplicate values."""
    return list(cast(Iterable[object], value)) if value else []


def iter_mappings(rows: Iterable[object]) -> Iterator[Mapping[str, Any]]:
    """Skip non-object rows only in feeds whose readers accept partial records."""
    return (row for row in rows if isinstance(row, Mapping))


def parse_mapping(value: object) -> dict[str, object]:
    """Preserve the original dictionary where optional evidence requires a JSON object."""
    return value if isinstance(value, dict) else {}


def parse_section(value: object) -> Mapping[str, object]:
    """A missing optional section has no fields. Invalid populated sections still fail on access."""
    return cast(Mapping[str, object], value) if value else {}


def iter_records(rows: Iterable[object]) -> Iterator[dict[str, object]]:
    """Some legacy feeds only admit dictionaries, excluding other mapping types."""
    return (row for row in rows if isinstance(row, dict))


def iter_record_items(
    rows: Iterable[tuple[_T, object]],
) -> Iterator[tuple[_T, dict[str, object]]]:
    """Keep source keys and ranks when an invalid record is skipped."""
    return ((key, row) for key, row in rows if isinstance(row, dict))


def parse_records(value: object) -> list[dict[str, object]]:
    """Materialize before filtering to retain the input's original iteration semantics."""
    return list(iter_records(parse_values(value)))


def parse_required_record(value: object, error: Callable[[], Exception]) -> dict[str, object]:
    """Require a JSON object, preserving the caller's domain error and original record."""
    if not isinstance(value, dict):
        raise error()
    return value


@overload
def parse_required_mapping(value: Mapping[str, _T], error: Callable[[], Exception]) -> Mapping[str, _T]: ...


@overload
def parse_required_mapping(value: object, error: Callable[[], Exception]) -> Mapping[str, object]: ...


def parse_required_mapping(value: object, error: Callable[[], Exception]) -> Mapping[str, object]:
    """Accept read-only mappings as well as JSON objects from injected providers."""
    if not isinstance(value, Mapping):
        raise error()
    return value


def parse_required_list(value: object, error: Callable[[], Exception]) -> list[object]:
    """Keep ordered input rows intact. Their schemas belong to the consuming domain."""
    if not isinstance(value, list):
        raise error()
    return value


def parse_optional_record(value: object) -> dict[str, object] | None:
    """Keep an empty JSON object distinct from a missing or non-object field."""
    return value if isinstance(value, dict) else None


def parse_record_field(value: object, key: str) -> dict[str, object] | None:
    """Read a nested object without allocating a default or copying its contents."""
    record = parse_optional_record(value)
    return parse_optional_record(record.get(key)) if record is not None else None


@overload
def parse_optional_mapping(value: Mapping[str, _T]) -> Mapping[str, _T]: ...


@overload
def parse_optional_mapping(value: object) -> Mapping[str, object] | None: ...


def parse_optional_mapping(value: object) -> Mapping[str, object] | None:
    """Read evidence where the source also accepts immutable mappings."""
    return value if isinstance(value, Mapping) else None


def parse_optional_list(value: object) -> list[object] | None:
    """Return the original array, distinguishing a non-array from an empty result."""
    return value if isinstance(value, list) else None
