"""Path safety rules for every filesystem tool.

All paths given to tools are resolved against the configured project_root and
must stay inside it. Rejected: ".." escapes, absolute paths outside the root,
symlink escapes, anything under .git/ or .delegate/, and files named .env*.
"""

from __future__ import annotations

from pathlib import Path

FORBIDDEN_DIRS = frozenset({".git", ".delegate"})


class PathSecurityError(ValueError):
    """Raised when a requested path is outside the allowed area."""


def _reject_forbidden_parts(parts: tuple[str, ...], original: str) -> None:
    for part in parts:
        if part == "..":
            raise PathSecurityError(f"path contains '..': {original}")
        if part in FORBIDDEN_DIRS:
            raise PathSecurityError(
                f"path is inside forbidden directory '{part}': {original}"
            )
        if part.startswith(".env"):
            raise PathSecurityError(
                f"path matches forbidden name '.env*': {original}"
            )


def resolve_safe_path(root: Path, path: str) -> Path:
    """Resolve ``path`` under ``root`` or raise PathSecurityError.

    Checks are applied both to the lexical path (before resolving symlinks)
    and to the fully resolved path, so a symlink pointing at e.g.
    ``root/.git/config`` or outside the project is rejected too.
    """
    if not isinstance(path, str) or not path.strip():
        raise PathSecurityError("path must be a non-empty string")
    if "\x00" in path:
        raise PathSecurityError("path contains a NUL byte")

    root = root.resolve()
    candidate = Path(path)
    if not candidate.is_absolute():
        candidate = root / candidate

    # Lexical check: catches ".." escapes before any filesystem access.
    try:
        rel = candidate.relative_to(root)
    except ValueError:
        raise PathSecurityError(f"path escapes project root: {path}") from None
    _reject_forbidden_parts(rel.parts, path)

    # Resolved check: catches symlinks that leave the root or point into
    # forbidden areas (e.g. a link named "x" -> root/.git/config).
    resolved = candidate.resolve()
    if resolved != root:
        try:
            rel_resolved = resolved.relative_to(root)
        except ValueError:
            raise PathSecurityError(
                f"path resolves outside project root: {path}"
            ) from None
        _reject_forbidden_parts(rel_resolved.parts, path)

    return resolved
