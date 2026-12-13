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

import fnmatch
import os
import re
from pathlib import Path, PurePosixPath, PureWindowsPath


class PathValidationError(Exception):
    """Raised when a filesystem path escapes the allowed workspace root."""


# -- Secrets Blocklist (issue #157) --

DEFAULT_BLOCKED_PATTERNS: list[str] = [
    ".env", ".env.*", ".env.example",
    "*.pem", "*.key", "*.p12", "*.pfx",
    "id_rsa", "id_ed25519",
]


def is_blocked_path(path: str, patterns: list[str] | None = None) -> bool:
    """Check if a file path matches any blocked security pattern.

    Matches against the filename component only, so nested paths
    like 'some/dir/.env' are still caught.

    Args:
        path: File path to check (relative or absolute).
        patterns: Glob patterns to match against. Defaults to
            DEFAULT_BLOCKED_PATTERNS.

    Returns:
        True if the path matches any blocked pattern.
    """
    if patterns is None:
        patterns = DEFAULT_BLOCKED_PATTERNS

    # Case-insensitive: '.ENV' is the same file as '.env' on macOS/Windows.
    filename = Path(path).name.lower()
    return any(fnmatch.fnmatchcase(filename, pattern.lower()) for pattern in patterns)


# -- Directory rules (issue #208) --

# Never readable or writable by agents. A hook in .git/hooks runs on the
# host the next time git is used, which would bypass the E2B sandbox.
ALWAYS_DENIED_DIRS: tuple[str, ...] = (".git",)

# Writable only with an explicit opt-in: these change how code runs on the
# host or in CI (workflows, Claude Code settings/hooks, VS Code tasks).
DEFAULT_PROTECTED_WRITE_DIRS: tuple[str, ...] = (".github/workflows", ".claude", ".vscode")

ALLOW_PROTECTED_WRITES_ENV = "AGENT_ALLOW_PROTECTED_WRITES"


def protected_write_dirs() -> tuple[str, ...]:
    """Protected write dirs, or none if AGENT_ALLOW_PROTECTED_WRITES is set to a true value."""
    if os.getenv(ALLOW_PROTECTED_WRITES_ENV, "").strip().lower() in ("1", "true", "yes", "on"):
        return ()
    return DEFAULT_PROTECTED_WRITE_DIRS


def _parts_lower(path: str | Path) -> list[str]:
    norm = str(path).replace("\\", "/")
    return [p.lower() for p in PurePosixPath(norm).parts if p not in ("", ".", "/")]


def _contains_dir(parts: list[str], rule: str) -> bool:
    """True if the rule's segments appear consecutively anywhere in ``parts``."""
    rule_parts = _parts_lower(rule)
    n = len(rule_parts)
    return any(parts[i:i + n] == rule_parts for i in range(len(parts) - n + 1))


def path_policy_violation(
    path: str | Path,
    *,
    write: bool,
    protected_dirs: tuple[str, ...] | list[str] | None = None,
) -> str | None:
    """Return why ``path`` is off-limits, or None if allowed.

    Matching is by directory segment and case-insensitive, so nested paths
    (``sub/.git/config``) and ``.GIT`` are caught. Pass a path relative to
    the security root when possible. ``protected_dirs`` defaults to
    ``protected_write_dirs()``.
    """
    parts = _parts_lower(path)
    for d in ALWAYS_DENIED_DIRS:
        if _contains_dir(parts, d):
            return f"paths inside {d}/ are never accessible to agents"
    if write:
        dirs = protected_write_dirs() if protected_dirs is None else protected_dirs
        for d in dirs:
            if _contains_dir(parts, d):
                return (f"writes to {d}/ are blocked by default "
                        f"(set {ALLOW_PROTECTED_WRITES_ENV}=1 to allow)")
    return None


# -- Agent-supplied path validation (issue #207) --

_DRIVE_RE = re.compile(r"^[A-Za-z]:")


def validate_agent_path(path: str) -> str:
    """Check a file path that an LLM put in a Blueprint, SubTask or FailureReport.

    Agent paths must be plain repo-relative paths. Rejects (``ValueError``):
    empty paths, absolute paths (POSIX, Windows drive or UNC), any ``..``
    segment, anything inside ``.git/``, and files matching the secrets
    blocklist. Returns the path normalised to forward slashes, without a
    leading ``./``.

    This is a schema-level check. File access still goes through
    ``resolve_contained``, which also catches symlinks.
    """
    if not isinstance(path, str):
        raise ValueError(f"path must be a string, got {type(path).__name__}")
    raw = path.strip()
    if not raw:
        raise ValueError("empty path")
    if "\x00" in raw:
        raise ValueError(f"path contains a NUL byte: {raw!r}")

    norm = raw.replace("\\", "/")
    if norm.startswith("/") or _DRIVE_RE.match(norm) or PureWindowsPath(raw).is_absolute():
        raise ValueError(f"absolute paths are not allowed: {raw!r}")

    parts = [p for p in PurePosixPath(norm).parts if p not in ("", ".")]
    if not parts:
        raise ValueError(f"path has no file component: {raw!r}")
    if ".." in parts:
        raise ValueError(f"'..' segments are not allowed: {raw!r}")
    cleaned = "/".join(parts)
    # Agent target paths are write targets: apply the write rules (#208).
    violation = path_policy_violation(cleaned, write=True)
    if violation:
        raise ValueError(f"{violation}: {raw!r}")
    if is_blocked_path(cleaned):
        raise ValueError(f"path matches the secrets blocklist: {raw!r}")
    return cleaned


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


# -- Sandbox uploads (issue #209) --

def sandbox_upload_violation(path: str) -> str | None:
    """Return why ``path`` must not be uploaded to a sandbox, or None if fine.

    Applies to every file sent to E2B: no secrets-blocklist matches, nothing
    inside ``.git/``, and only plain relative paths.
    """
    if not isinstance(path, str) or not path.strip():
        return "empty path"
    if "\x00" in path:
        return "NUL byte in path"
    norm = path.replace("\\", "/")
    if norm.startswith("/") or _DRIVE_RE.match(norm):
        return "absolute path"
    if ".." in PurePosixPath(norm).parts:
        return "'..' segment"
    if is_blocked_path(norm):
        return "matches the secrets blocklist"
    return path_policy_violation(norm, write=False)
