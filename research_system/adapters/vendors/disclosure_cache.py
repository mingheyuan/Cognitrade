"""Disk operations shared by the existing CNINFO document and issuer caches."""

from __future__ import annotations

import json
import logging
import os
from pathlib import Path
from typing import Literal

_LOGGER = logging.getLogger(__name__)


def disclosure_cache_directory(name: Literal["cninfo_disclosures", "cninfo_annual_reports"]) -> Path | None:
    if os.environ.get("PYTEST_CURRENT_TEST"):
        return None
    try:
        from research_system.runtime.platform.settings import Settings

        directory = Path(Settings.from_env().workspace_root) / "cache" / name
        directory.mkdir(parents=True, exist_ok=True)
    except (ImportError, OSError, TypeError, ValueError) as exc:
        # Failure to prepare the local cache does not invalidate the remote document.
        _LOGGER.warning("cninfo.cache setup failed type=%s", type(exc).__name__)
    else:
        return directory
    return None


def publish_disclosure(path: Path, payload: object) -> None:
    try:
        tmp = path.with_suffix(f".{os.getpid()}.tmp")
        tmp.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
        os.replace(tmp, path)
    except (OSError, TypeError, ValueError, OverflowError, RecursionError) as exc:
        # The caller can still use the already-parsed response.
        _LOGGER.warning("cninfo.cache publish failed type=%s", type(exc).__name__)
