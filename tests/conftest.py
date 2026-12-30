"""Shared fixtures: a tiny git project and a configured app state."""

from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

from delegate_mcp import state
from delegate_mcp.config import Config


def _git(root: Path, *args: str) -> None:
    subprocess.run(
        ["git", *args],
        cwd=root,
        check=True,
        capture_output=True,
        env={
            **subprocess.os.environ,
            "GIT_AUTHOR_NAME": "t",
            "GIT_AUTHOR_EMAIL": "t@t.t",
            "GIT_COMMITTER_NAME": "t",
            "GIT_COMMITTER_EMAIL": "t@t.t",
        },
    )


@pytest.fixture
def project(tmp_path: Path) -> Path:
    """A small git repository with a few files, an .env and a .git dir."""
    root = tmp_path / "project"
    root.mkdir()
    _git(root, "init", "-q")
    _git(root, "config", "user.email", "t@t.t")
    _git(root, "config", "user.name", "t")
    (root / "README.md").write_text("# demo\n", encoding="utf-8")
    (root / "src").mkdir()
    (root / "src" / "app.py").write_text("def main():\n    return 1\n", encoding="utf-8")
    (root / ".env").write_text("SECRET=1\n", encoding="utf-8")
    _git(root, "add", "-A")
    _git(root, "commit", "-q", "-m", "init")
    return root


@pytest.fixture
def configured(project: Path) -> Config:
    """App state configured to use the fixture project."""
    cfg = Config(
        project_root=project,
        worker_model="test/model",
        task_timeout_s=60,
        port=8000,
        allowed_acceptance_prefixes=("pytest", "python -m pytest"),
    )
    state.set_config(cfg)
    yield cfg
    state.clear()
