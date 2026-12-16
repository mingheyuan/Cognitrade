"""Shallow reads of optional, unversioned fields in stored JSON and provider payloads."""

from __future__ import annotations

from collections.abc import Iterable, Iterator, Mapping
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
