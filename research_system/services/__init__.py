from __future__ import annotations

from importlib import import_module
from types import ModuleType
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from . import memory
    from .memory import MemoryExpirationScheduler

__all__ = [
    "MemoryExpirationScheduler",
    "memory",
]

_EXPORTS = {
    "memory": "research_system.services.memory",
}


def __getattr__(name: str) -> ModuleType | type[MemoryExpirationScheduler]:
    if name == "MemoryExpirationScheduler":
        from .memory import MemoryExpirationScheduler

        return MemoryExpirationScheduler
    try:
        module_name = _EXPORTS[name]
    except KeyError as exc:
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}") from exc
    value = import_module(module_name)
    globals()[name] = value
    return value


def __dir__() -> list[str]:
    return sorted(set(globals()) | set(__all__))
