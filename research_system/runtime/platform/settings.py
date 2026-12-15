"""Runtime workspace setup and the shared configuration model."""

from __future__ import annotations

from pathlib import Path

from research_system.configuration import Settings, build_settings_from_env
from research_system.runtime.workspace.layout import (
    ensure_workspace_layout as ensure_workspace_layout_impl,
)

__all__ = ["Settings", "build_settings_from_env", "ensure_workspace_layout"]


def ensure_workspace_layout(settings: Settings, template_root: Path | None = None) -> None:
    ensure_workspace_layout_impl(settings, template_root=template_root)
