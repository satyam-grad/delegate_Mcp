"""Milestone 1 check: path traversal, .env and .git are rejected."""

from __future__ import annotations

from pathlib import Path

import pytest

from delegate_mcp import files
from delegate_mcp.security import PathSecurityError


@pytest.mark.parametrize("tool,args", [
    (files.read_file, ("../etc/passwd",)),
    (files.list_files, ("../etc",)),
    (files.read_file, ("/etc/passwd",)),
    (files.list_files, ("/etc",)),
])
def test_parent_escape_rejected(configured, tool, args):
    with pytest.raises(PathSecurityError):
        tool(*args)


def test_read_file_rejects_dot_env(configured, project: Path):
    # .env exists in the fixture project: it must be a security rejection,
    # not a "file not found" error.
    with pytest.raises(PathSecurityError, match=r"\.env"):
        files.read_file(".env")


def test_read_file_rejects_git_config(configured):
    with pytest.raises(PathSecurityError, match=r"\.git"):
        files.read_file(".git/config")


def test_list_files_rejects_git_and_delegate_dirs(configured):
    with pytest.raises(PathSecurityError, match=r"\.git"):
        files.list_files(".git")
    with pytest.raises(PathSecurityError, match=r"\.delegate"):
        files.list_files(".delegate/jobs")


def test_nested_parent_escape_rejected(configured):
    with pytest.raises(PathSecurityError):
        files.read_file("src/../../etc/passwd")


def test_symlink_escape_rejected(configured, project: Path, tmp_path: Path):
    (project / "leak").symlink_to(tmp_path / "outside.txt")
    with pytest.raises(PathSecurityError, match="outside project root"):
        files.read_file("leak")

    (project / "gitlink").symlink_to(project / ".git" / "config")
    with pytest.raises(PathSecurityError, match=r"\.git"):
        files.read_file("gitlink")


def test_happy_paths_work(configured, project: Path):
    assert files.read_file("README.md") == "# demo"
    assert files.read_file("src/app.py", start_line=2, end_line=2) == "    return 1"
    listing = files.list_files(".")
    assert "README.md" in listing
    assert "src/" in listing
    status = files.git_status()
    assert status.startswith("# branch") or "## " in status or status.startswith("#")
