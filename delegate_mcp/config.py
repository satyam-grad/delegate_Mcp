"""Configuration loading for delegate-mcp.

config.json is loaded once at server start. The MCP secret is never read from
config.json and never stored anywhere except the process environment; it must
not be logged or returned by any tool.
"""

from __future__ import annotations

import json
import os
from dataclasses import dataclass
from pathlib import Path
from typing import Any


class ConfigError(ValueError):
    """Raised when config.json is missing/invalid or MCP_SECRET is unset."""


@dataclass(frozen=True)
class Config:
    project_root: Path
    worker_model: str
    task_timeout_s: int = 900
    port: int = 8010
    allowed_acceptance_prefixes: tuple[str, ...] = ()
    worker_env_passthrough: tuple[str, ...] = ()


def load_config(path: str | os.PathLike[str] | None = None) -> Config:
    """Load config.json.

    The file path is taken from ``path``, else the DELEGATE_CONFIG env var,
    else ``./config.json``. A relative ``project_root`` is resolved relative
    to the config file's directory.
    """
    cfg_path = (
        Path(path)
        if path is not None
        else Path(os.environ.get("DELEGATE_CONFIG", "config.json"))
    )
    try:
        raw_text = cfg_path.read_text(encoding="utf-8")
    except FileNotFoundError:
        raise ConfigError(f"config file not found: {cfg_path}") from None
    try:
        raw: Any = json.loads(raw_text)
    except json.JSONDecodeError as exc:
        raise ConfigError(f"config file is not valid JSON: {cfg_path}: {exc}") from None
    if not isinstance(raw, dict):
        raise ConfigError("config root must be a JSON object")

    project_root_raw = raw.get("project_root")
    if not isinstance(project_root_raw, str) or not project_root_raw.strip():
        raise ConfigError("config: 'project_root' must be a non-empty string")
    project_root = Path(project_root_raw).expanduser()
    if not project_root.is_absolute():
        project_root = (cfg_path.parent / project_root).resolve()
    if not project_root.is_dir():
        raise ConfigError(f"config: project_root is not a directory: {project_root}")

    worker_model = raw.get("worker_model")
    if not isinstance(worker_model, str) or not worker_model.strip():
        raise ConfigError("config: 'worker_model' must be a non-empty string")

    task_timeout_s = raw.get("task_timeout_s", 900)
    if isinstance(task_timeout_s, bool) or not isinstance(task_timeout_s, int) or task_timeout_s <= 0:
        raise ConfigError("config: 'task_timeout_s' must be a positive integer")

    port = raw.get("port", 8000)
    if isinstance(port, bool) or not isinstance(port, int) or not (1 <= port <= 65535):
        raise ConfigError("config: 'port' must be an integer in 1..65535")

    prefixes_raw = raw.get("allowed_acceptance_prefixes", [])
    if not isinstance(prefixes_raw, list) or not all(
        isinstance(p, str) and p.strip() for p in prefixes_raw
    ):
        raise ConfigError("config: 'allowed_acceptance_prefixes' must be a list of non-empty strings")

    # Extra env var names the server may hand to worker/acceptance children.
    # The child env is an allowlist: only PATH/LANG/LC_ALL/TERM/HOME plus these.
    passthrough_raw = raw.get("worker_env_passthrough", [])
    if not isinstance(passthrough_raw, list) or not all(
        isinstance(p, str) and p.strip() for p in passthrough_raw
    ):
        raise ConfigError(
            "config: 'worker_env_passthrough' must be a list of non-empty strings"
        )

    return Config(
        project_root=project_root,
        worker_model=worker_model.strip(),
        task_timeout_s=task_timeout_s,
        port=port,
        allowed_acceptance_prefixes=tuple(prefixes_raw),
        worker_env_passthrough=tuple(passthrough_raw),
    )


def require_secret() -> str:
    """Return the MCP_SECRET env var, or raise. The value is never logged."""
    secret = os.environ.get("MCP_SECRET", "")
    if not secret:
        raise ConfigError("MCP_SECRET environment variable is required")
    if any(c.isspace() for c in secret) or "/" in secret:
        raise ConfigError("MCP_SECRET must not contain whitespace or '/'")
    return secret
