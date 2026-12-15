"""Isolated VeighNa bindings shared by deployment checks and paper matching."""

from __future__ import annotations

import os
import sys
from importlib import import_module, metadata
from importlib.util import find_spec
from pathlib import Path
from tempfile import gettempdir
from threading import RLock
from typing import Any, Protocol, cast

from research_system.runtime.event_store import record_runtime_failure
from research_system.runtime.presentation.display import localize_runtime_error

_NATIVE_IMPORT_LOCK = RLock()


class _VeighNaPaths(Protocol):
    TRADER_DIR: Path
    TEMP_DIR: Path


class VeighNaRuntime:
    """Bind the installed PaperAccount engine to an isolated storage root."""

    engine_name = "veighna-paperaccount"

    def __init__(self, runtime_root: Path | None) -> None:
        self.runtime_root = Path(
            runtime_root or Path(gettempdir()) / "cognitrade" / "veighna_runtime"
        ).resolve()
        self._available = False
        self._load_error: str | None = None
        self._native: dict[str, Any] = {}
        if find_spec("vnpy") and find_spec("vnpy_paperaccount"):
            try:
                self._native = self._load_native_bindings()
                self._available = True
            except Exception as exc:  # noqa: BLE001 - Native VeighNa initialization is an optional third-party boundary.
                record_runtime_failure("paper.load_engine", exc)
                self._load_error = localize_runtime_error(
                    exc,
                    fallback="VeighNa 撮合依赖加载失败。",
                )

    def status(self) -> dict[str, Any]:
        versions: dict[str, str | None] = {}
        for package in ("vnpy", "vnpy_paperaccount"):
            try:
                versions[package] = metadata.version(package)
            except metadata.PackageNotFoundError:
                versions[package] = None
        return {
            "engine": self.engine_name if self._available else "cognitrade-compatible",
            "available": self._available,
            "versions": versions,
            "mode": "headless_tick_crossing",
            "cash_ledger": "cognitrade-sqlite",
            "load_error": self._load_error,
            "capabilities": {
                "market_orders": True,
                "limit_orders": True,
                "stop_orders": False,
                "tick_crossing": self._available,
                "fund_accounting": False,
            },
        }

    def _load_native_bindings(self) -> dict[str, Any]:
        """Load VeighNa with all writable state rooted in Cognitrade storage.

        VeighNa resolves ``.vntrader`` while importing ``vnpy.trader.utility``
        and its logger opens a file during the later engine import.  A service
        account can have a read-only or unavailable home directory, so relying
        on ``Path.home()`` makes an apparently available engine fail on its
        first fill.  The import lock also protects the temporary HOME override
        and Python's process-global module initialisation.
        """

        with _NATIVE_IMPORT_LOCK:
            self.runtime_root.mkdir(parents=True, exist_ok=True)
            temp_dir = self.runtime_root / ".vntrader"
            temp_dir.mkdir(parents=True, exist_ok=True)

            previous_home = os.environ.get("HOME")
            os.environ["HOME"] = str(self.runtime_root)
            try:
                utility = cast(_VeighNaPaths, import_module("vnpy.trader.utility"))
            finally:
                if previous_home is None:
                    os.environ.pop("HOME", None)
                else:
                    os.environ["HOME"] = previous_home

            # The module may already have been imported by another adapter in
            # this process. Rebind both globals before importing the engine so
            # settings and logs still use this controlled writable directory.
            utility.TRADER_DIR = self.runtime_root
            utility.TEMP_DIR = temp_dir
            runtime_path = str(self.runtime_root)
            if runtime_path not in sys.path:
                sys.path.append(runtime_path)

            constants = import_module("vnpy.trader.constant")
            objects = import_module("vnpy.trader.object")
            paper_engine = import_module("vnpy_paperaccount.engine")
            return {
                "Direction": constants.Direction,
                "Exchange": constants.Exchange,
                "Offset": constants.Offset,
                "OrderType": constants.OrderType,
                "Product": constants.Product,
                "ContractData": objects.ContractData,
                "OrderRequest": objects.OrderRequest,
                "TickData": objects.TickData,
                "EVENT_TRADE": paper_engine.EVENT_TRADE,
                "PaperEngine": paper_engine.PaperEngine,
            }
