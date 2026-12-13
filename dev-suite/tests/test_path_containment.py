"""Regression tests for path containment (issue #206).

Covers the escapes found in review:
- string-prefix check let `../proj-secrets/x` through when the workspace is `proj`
- `_resolve_target_path` accepted absolute paths and `..` escapes
- a home-folder git repo widened the boundary to the whole home folder
"""

from pathlib import Path

import pytest

from src.orchestrator import _find_repo_root, _resolve_target_path
from src.tools import paths
from src.tools.paths import PathValidationError, find_repo_root, resolve_contained
from src.tools.provider import _validate_path


@pytest.fixture
def repo(tmp_path):
    """repo/ (git) with dev-suite/ workspace, dashboard/ sibling, and a sibling-prefix dir outside."""
    root = tmp_path / "repo"
    (root / ".git").mkdir(parents=True)
    ws = root / "dev-suite"
    (ws / "src").mkdir(parents=True)
    (ws / "src" / "main.py").write_text("x = 1\n")
    (root / "dashboard").mkdir()
    (root / "dashboard" / "app.ts").write_text("export {}\n")
    secrets = tmp_path / "repo-secrets"
    secrets.mkdir()
    (secrets / "key.txt").write_text("secret\n")
    return root, ws


# -- Sibling-prefix bypass (the startswith bug) --

def test_validate_path_rejects_sibling_with_same_prefix(repo):
    root, _ = repo
    with pytest.raises(PathValidationError):
        _validate_path("../repo-secrets/key.txt", root)


def test_resolve_target_rejects_sibling_with_same_prefix(repo):
    root, ws = repo
    with pytest.raises(PathValidationError):
        _resolve_target_path("../../repo-secrets/key.txt", ws, root)


# -- _resolve_target_path escapes --

@pytest.mark.parametrize("bad", ["/etc/passwd", "../../x", "src/../../../x", ""])
def test_resolve_target_rejects_escapes(repo, bad):
    root, ws = repo
    with pytest.raises(PathValidationError):
        _resolve_target_path(bad, ws, root)


def test_resolve_target_allows_workspace_and_sibling_paths(repo):
    root, ws = repo
    assert _resolve_target_path("src/main.py", ws, root) == (ws / "src" / "main.py").resolve()
    assert _resolve_target_path("dashboard/app.ts", ws, root) == (root / "dashboard" / "app.ts").resolve()


def test_absolute_path_inside_boundary_is_allowed(repo):
    root, ws = repo
    target = ws / "src" / "main.py"
    assert resolve_contained(str(target), ws, root) == target.resolve()


def test_symlink_pointing_outside_is_rejected(repo, tmp_path):
    root, ws = repo
    link = ws / "escape"
    link.symlink_to(tmp_path / "repo-secrets")
    with pytest.raises(PathValidationError):
        resolve_contained("escape/key.txt", ws, root)


# -- Unsafe boundaries --

def test_repo_root_never_widens_to_home(tmp_path, monkeypatch):
    home = tmp_path / "home"
    (home / ".git").mkdir(parents=True)  # e.g. a dotfiles repo
    project = home / "projects" / "app"
    project.mkdir(parents=True)
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: home))
    assert find_repo_root(project) == project.resolve()
    assert _find_repo_root(project) == project.resolve()


def test_repo_root_found_normally(repo):
    root, ws = repo
    assert find_repo_root(ws) == root.resolve()


def test_is_contained(repo, tmp_path):
    root, ws = repo
    assert paths.is_contained(ws / "src", root)
    assert not paths.is_contained(tmp_path / "repo-secrets", root)


# -- apply_code refuses to write outside the boundary --

async def test_apply_code_skips_unsafe_target_paths(repo):
    from src.agents.architect import Blueprint
    from src.orchestrator import apply_code_node

    root, ws = repo
    # model_construct skips the #207 schema validation, to prove the
    # read-side containment check holds on its own (defense in depth).
    bp = Blueprint.model_construct(
        task_id="t1",
        target_files=["../../repo-secrets/key.txt", "/etc/hostname", "src/main.py"],
        instructions="x",
        constraints=[],
        acceptance_criteria=["y"],
    )
    state = {
        "blueprint": bp,
        "workspace_root": str(ws),
        "generated_code": "",
        "tool_calls_log": [{"tool": "filesystem_write", "success": True, "agent": "developer"}],
        "trace": [],
    }
    result = await apply_code_node(state)
    paths_read = [f["path"] for f in result["parsed_files"]]
    assert paths_read == ["src/main.py"]
    assert any("unsafe target path" in t for t in result["trace"])


def test_unknown_home_fails_closed(repo, monkeypatch):
    """If the home folder can't be determined, don't trust ancestor repo roots."""
    root, ws = repo

    def boom(cls):
        raise RuntimeError("no home")

    monkeypatch.setattr(Path, "home", classmethod(boom))
    assert find_repo_root(ws) == ws.resolve()
