from __future__ import annotations

from collections.abc import Mapping


class StrategyDomainError(RuntimeError):
    def __init__(
        self,
        code: str,
        message: str,
        *,
        status_code: int = 422,
        details: Mapping[str, object] | None = None,
    ) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.status_code = status_code
        self.details = {} if details is None else dict(details)


class StrategyNotFound(StrategyDomainError):
    def __init__(self) -> None:
        super().__init__("strategy_not_found", "未找到指定策略", status_code=404)


class StrategyConflict(StrategyDomainError):
    def __init__(self, code: str, message: str, *, details: Mapping[str, object] | None = None) -> None:
        super().__init__(code, message, status_code=409, details=details)


__all__ = ["StrategyConflict", "StrategyDomainError", "StrategyNotFound"]
