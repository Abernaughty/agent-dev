"""Shared path resolution and containment checks.

Every place that turns an agent-supplied path into a real file path goes
through this module, so the security boundary is enforced the same way
everywhere (issue #206).

Two roots are involved:

- ``workspace_root``: the folder a task works in (e.g. ``repo/dev-suite``).
- ``allowed_root``: the security boundary. Usually the enclosing git repo,
  so agents can reach sibling folders in a monorepo (e.g. ``repo/dashboard``).

Containment uses ``Path.is_relative_to`` on fully resolved paths. A plain
string-prefix check is not safe: ``/x/proj-secrets`` starts with ``/x/proj``.
"""

from __future__ import annotations

from pathlib import Path


class PathValidationError(Exception):
    """Raised when a filesystem path escapes the allowed workspace root."""


def _is_unsafe_boundary(path: Path) -> bool:
    """True for folders too broad to be a security boundary.

    The user's home folder or the filesystem root can end up as the "repo
    root" when they hold a ``.git`` folder (e.g. a dotfiles repo in ``~``).
    Using them as the boundary would expose everything under them.
    """
    path = path.resolve()
    if path == Path(path.anchor):
        return True
    try:
        return path == Path.home().resolve()
    except (RuntimeError, OSError, KeyError):
        # Home folder can't be determined (e.g. HOME unset in a container).
        # Fail closed: treat the candidate as too broad, so callers fall back
        # to the workspace itself rather than a possibly-home repo root.
        return True


def find_repo_root(start: Path) -> Path:
    """Return the nearest ancestor of ``start`` that contains ``.git``.

    Falls back to ``start`` when there is no ``.git`` above it, or when the
    match is an ancestor that is too broad to be a boundary, i.e. the home
    folder or filesystem root (see ``_is_unsafe_boundary``). If ``start``
    itself is such a folder, it is returned as-is: the workspace was
    deliberately set there, and nothing wider is ever returned.
    """
    start = start.resolve()
    for candidate in (start, *start.parents):
        if (candidate / ".git").exists():
            if _is_unsafe_boundary(candidate) and candidate != start:
                return start
            return candidate
    return start


def resolve_smart(requested: str | Path, workspace_root: Path, allowed_root: Path) -> Path:
    """Resolve ``requested`` against the workspace, or the repo for sibling folders.

    Prefers workspace-relative resolution. Falls back to repo-relative when
    the first path segment names a top-level folder that exists in the repo
    but not in the workspace (e.g. ``dashboard/...`` when the workspace is
    ``dev-suite/``). Does NOT check containment; use ``resolve_contained``.
    """
    workspace_root = workspace_root.resolve()
    allowed_root = allowed_root.resolve()

    if workspace_root == allowed_root:
        return (workspace_root / requested).resolve()

    parts = Path(requested).parts
    if parts and not Path(requested).is_absolute():
        first_segment = parts[0]
        in_workspace = (workspace_root / first_segment).exists()
        in_repo = (allowed_root / first_segment).exists()
        if not in_workspace and in_repo:
            return (allowed_root / requested).resolve()

    return (workspace_root / requested).resolve()


def is_contained(path: Path, root: Path) -> bool:
    """True if ``path`` resolves to ``root`` or somewhere inside it."""
    try:
        return path.resolve().is_relative_to(root.resolve())
    except (OSError, RuntimeError):
        return False


def resolve_contained(
    requested: str | Path | None,
    workspace_root: Path,
    allowed_root: Path | None = None,
) -> Path:
    """Resolve ``requested`` and check it stays inside the security boundary.

    ``allowed_root`` defaults to ``workspace_root``. Absolute paths are
    accepted only if they already point inside the boundary. Symlinks are
    resolved before the check, so a link pointing outside is rejected.

    Raises:
        PathValidationError: if the path is empty or resolves outside the boundary.
    """
    if requested is None or str(requested).strip() == "":
        raise PathValidationError("Empty path")

    security_root = (allowed_root or workspace_root).resolve()
    resolved = resolve_smart(requested, workspace_root, security_root)

    if not resolved.is_relative_to(security_root):
        raise PathValidationError(
            f"Path '{requested}' resolves to '{resolved}' which is outside "
            f"allowed root '{security_root}'"
        )
    return resolved
