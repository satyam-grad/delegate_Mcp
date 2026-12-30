"""Process-wide application state (config, job manager), set at server start."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:  # pragma: no cover
    from .config import Config

_config: "Config | None" = None
_manager: Any = None


def set_config(cfg: "Config") -> None:
    global _config
    _config = cfg


def get_config() -> "Config":
    if _config is None:
        raise RuntimeError("delegate-mcp is not configured")
    return _config


def clear() -> None:
    """Reset state (used by tests)."""
    global _config, _manager
    _config = None
    _manager = None


def set_manager(manager: Any) -> None:
    global _manager
    _manager = manager


def get_manager() -> Any:
    if _manager is None:
        raise RuntimeError("delegate-mcp job manager is not running")
    return _manager
