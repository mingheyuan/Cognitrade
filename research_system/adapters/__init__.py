from __future__ import annotations

from importlib import import_module
from types import ModuleType
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from . import storage, vendors
    from .storage import QdrantAdapter, QdrantUnavailableError

__all__ = [
    "QdrantAdapter",
    "QdrantUnavailableError",
    "storage",
    "vendors",
]

_EXPORTS = {
    "storage": "research_system.adapters.storage",
    "vendors": "research_system.adapters.vendors",
}


def __getattr__(name: str) -> type[QdrantAdapter | QdrantUnavailableError] | ModuleType:
    if name == "QdrantAdapter":
        from .storage import QdrantAdapter

        return QdrantAdapter
    if name == "QdrantUnavailableError":
        from .storage import QdrantUnavailableError

        return QdrantUnavailableError
    try:
        module_name = _EXPORTS[name]
    except KeyError as exc:
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}") from exc
    value = import_module(module_name)
    globals()[name] = value
    return value


def __dir__() -> list[str]:
    return sorted(set(globals()) | set(__all__))
