"""Read-only project inspection tools: list_files, read_file, git_status.

These are the only tools that touch the project's files, and they never run
shell commands (git_status uses a fixed `git status` argv).
"""

from __future__ import annotations

import subprocess

from . import state
from .security import resolve_safe_path


def list_files(path: str = ".", max_results: int = 200) -> str:
    """List the files and folders at `path` inside the project.

    Use this FIRST to explore the project structure before calling read_file.
    `path` is relative to the project root ("." = the root itself); directories
    are shown with a trailing "/". `max_results` caps how many entries are
    returned (default 200) - raise it or drill into subfolders to see more.
    Paths containing "..", absolute paths outside the project, and anything
    under .git/, .delegate/ or named .env* are rejected.
    """
    cfg = state.get_config()
    if isinstance(max_results, bool) or not isinstance(max_results, int) or max_results < 1:
        raise ValueError("max_results must be a positive integer")
    target = resolve_safe_path(cfg.project_root, path)
    if not target.is_dir():
        raise ValueError(f"not a directory: {path}")

    entries = sorted(target.iterdir(), key=lambda p: p.name)
    shown: list[str] = []
    truncated = False
    for entry in entries:
        if entry.name == ".git" or entry.name == ".delegate" or entry.name.startswith(".env"):
            continue
        if len(shown) >= max_results:
            truncated = True
            break
        shown.append(entry.name + ("/" if entry.is_dir() else ""))

    if not shown:
        return "(empty directory)"
    text = "\n".join(shown)
    if truncated:
        remaining = sum(
            1
            for e in entries
            if not (e.name == ".git" or e.name == ".delegate" or e.name.startswith(".env"))
        ) - len(shown)
        text += f"\n... truncated, {remaining} more not shown (raise max_results)"
    return text


def read_file(path: str, start_line: int = 1, end_line: int = 400) -> str:
    """Read lines `start_line`..`end_line` (1-based, inclusive) of a project file.

    Use after list_files to locate the file. Defaults to the first 400 lines;
    for longer files call again with a later start_line to page through.
    The same path restrictions as list_files apply; binary (non-UTF-8) files
    are rejected.
    """
    cfg = state.get_config()
    if isinstance(start_line, bool) or not isinstance(start_line, int) or start_line < 1:
        raise ValueError("start_line must be an integer >= 1")
    if isinstance(end_line, bool) or not isinstance(end_line, int) or end_line < start_line:
        raise ValueError("end_line must be an integer >= start_line")

    target = resolve_safe_path(cfg.project_root, path)
    if not target.is_file():
        raise ValueError(f"not a file: {path}")

    lines: list[str] = []
    try:
        with target.open("r", encoding="utf-8") as fh:
            for number, line in enumerate(fh, start=1):
                if number > end_line:
                    break
                if number >= start_line:
                    lines.append(line.rstrip("\n"))
    except UnicodeDecodeError:
        raise ValueError(f"not a UTF-8 text file: {path}") from None

    if not lines:
        raise ValueError(f"no lines in range {start_line}-{end_line}: {path}")
    return "\n".join(lines)


def git_status() -> str:
    """Show `git status --porcelain --branch` for the project root.

    Returns the current branch line plus one line per changed/untracked file.
    Use it before proposing changes and before merge_task to see what is
    already modified in the main working tree. Fails if the project root is
    not a git repository.
    """
    cfg = state.get_config()
    try:
        result = subprocess.run(
            ["git", "status", "--porcelain=v1", "--branch"],
            cwd=cfg.project_root,
            capture_output=True,
            text=True,
            timeout=30,
        )
    except FileNotFoundError:
        raise RuntimeError("git executable not found") from None
    except subprocess.TimeoutExpired:
        raise RuntimeError("git status timed out") from None
    if result.returncode != 0:
        raise RuntimeError(f"git status failed: {result.stderr.strip() or 'unknown error'}")
    return result.stdout.rstrip("\n") or "(clean)"
