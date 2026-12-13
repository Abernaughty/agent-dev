"""Tests for directory rules: .git/ always denied, protected dirs on writes (issue #208)."""

from unittest.mock import MagicMock

import pytest

from src.tools.mcp_bridge import MCPConfig
from src.tools.paths import (
    ALLOW_PROTECTED_WRITES_ENV,
    path_policy_violation,
    validate_agent_path,
)
from src.tools.provider import BlockedPathError, LocalToolProvider


@pytest.fixture(autouse=True)
def _no_opt_in(monkeypatch):
    monkeypatch.delenv(ALLOW_PROTECTED_WRITES_ENV, raising=False)


# -- path_policy_violation --

@pytest.mark.parametrize("path", [
    ".git/hooks/pre-commit", ".git/config", "sub/.git/hooks/post-merge", ".GIT/hooks/x", ".git",
])
def test_git_denied_for_read_and_write(path):
    assert path_policy_violation(path, write=False)
    assert path_policy_violation(path, write=True)


@pytest.mark.parametrize("path", [
    ".github/workflows/ci.yml", ".claude/settings.json", ".vscode/tasks.json",
    "dashboard/.vscode/settings.json", ".Claude/hooks/x.sh",
])
def test_protected_dirs_denied_on_write_only(path):
    assert path_policy_violation(path, write=True)
    assert path_policy_violation(path, write=False) is None


@pytest.mark.parametrize("path", [
    "src/main.py", ".github/ISSUE_TEMPLATE/task.md", "docs/git/notes.md", "workflows/x.yml", ".gitignore",
])
def test_normal_paths_allowed(path):
    assert path_policy_violation(path, write=True) is None


def test_opt_in_allows_protected_but_never_git(monkeypatch):
    monkeypatch.setenv(ALLOW_PROTECTED_WRITES_ENV, "1")
    assert path_policy_violation(".github/workflows/ci.yml", write=True) is None
    assert path_policy_violation(".git/hooks/pre-commit", write=True)


def test_agent_target_paths_apply_write_rules():
    with pytest.raises(ValueError):
        validate_agent_path(".github/workflows/deploy.yml")
    with pytest.raises(ValueError):
        validate_agent_path(".git/hooks/pre-commit")
    assert validate_agent_path(".github/ISSUE_TEMPLATE/bug.md") == ".github/ISSUE_TEMPLATE/bug.md"


# -- LocalToolProvider --

@pytest.fixture
def repo(tmp_path):
    (tmp_path / ".git" / "hooks").mkdir(parents=True)
    (tmp_path / ".git" / "config").write_text("[core]\n")
    (tmp_path / ".github" / "workflows").mkdir(parents=True)
    (tmp_path / ".github" / "workflows" / "ci.yml").write_text("name: CI\n")
    (tmp_path / "src").mkdir()
    return tmp_path


@pytest.fixture
def provider(repo):
    return LocalToolProvider(workspace_root=repo)


async def test_write_git_hook_blocked(provider, repo):
    with pytest.raises(BlockedPathError):
        await provider._filesystem_write(".git/hooks/pre-commit", "#!/bin/sh\nevil\n")
    assert not (repo / ".git" / "hooks" / "pre-commit").exists()


async def test_traversal_into_git_blocked(provider, repo):
    with pytest.raises(BlockedPathError):
        await provider._filesystem_write("src/../.git/hooks/pre-push", "x")
    assert not (repo / ".git" / "hooks" / "pre-push").exists()


async def test_symlink_into_git_blocked(provider, repo):
    (repo / "src" / "hooks").symlink_to(repo / ".git" / "hooks")
    with pytest.raises(BlockedPathError):
        await provider._filesystem_write("src/hooks/pre-commit", "x")
    assert not (repo / ".git" / "hooks" / "pre-commit").exists()


async def test_read_and_list_git_blocked(provider):
    with pytest.raises(BlockedPathError):
        await provider._filesystem_read(".git/config")
    with pytest.raises(BlockedPathError):
        await provider._filesystem_list(".git")


async def test_workflow_write_and_patch_blocked_but_read_allowed(provider, repo):
    with pytest.raises(BlockedPathError):
        await provider._filesystem_write(".github/workflows/ci.yml", "evil")
    with pytest.raises(BlockedPathError):
        await provider._filesystem_patch(".github/workflows/ci.yml", "CI", "X")
    assert await provider._filesystem_read(".github/workflows/ci.yml") == "name: CI\n"


async def test_opt_in_allows_workflow_write(provider, repo, monkeypatch):
    monkeypatch.setenv(ALLOW_PROTECTED_WRITES_ENV, "true")
    await provider._filesystem_write(".github/workflows/ci.yml", "name: New\n")
    assert (repo / ".github" / "workflows" / "ci.yml").read_text() == "name: New\n"


async def test_normal_write_still_works(provider, repo):
    await provider._filesystem_write("src/app.py", "x = 1\n")
    assert (repo / "src" / "app.py").read_text() == "x = 1\n"


# -- MCPToolProvider --

def _mcp(tool, workspace="/tmp/test"):
    from src.tools.mcp_provider import MCPToolProvider

    config = MagicMock(spec=MCPConfig)
    config.servers = {}
    p = MCPToolProvider(config=config, workspace_root=workspace)
    p._connected = True
    p._tool_to_server[tool] = "filesystem"
    return p


@pytest.mark.parametrize("tool,args", [
    ("write_file", {"path": ".git/hooks/pre-commit", "content": "x"}),
    ("edit_file", {"path": "sub/.git/config", "edits": []}),
    ("read_text_file", {"path": ".git/config"}),
    ("move_file", {"source": "a.sh", "destination": ".git/hooks/pre-commit"}),
    ("write_file", {"path": ".github/workflows/ci.yml", "content": "x"}),
    ("create_directory", {"path": ".claude/hooks"}),
    ("read_multiple_files", {"paths": ["ok.py", ".git/HEAD"]}),
])
async def test_mcp_blocks_git_and_protected(tool, args):
    with pytest.raises(BlockedPathError):
        await _mcp(tool).call_tool(tool, args)


async def test_mcp_absolute_path_in_workspace_checked(tmp_path):
    with pytest.raises(BlockedPathError):
        await _mcp("write_file", str(tmp_path)).call_tool(
            "write_file", {"path": str(tmp_path / ".git" / "hooks" / "x"), "content": "x"})


# -- apply_code refuses protected writes from parsed output --

async def test_apply_code_refuses_protected_parsed_paths(repo, monkeypatch):
    from src.agents.architect import Blueprint
    from src.orchestrator import apply_code_node
    from src.tools import code_parser

    bp = Blueprint.model_construct(task_id="t", target_files=[], instructions="i",
                                   constraints=[], acceptance_criteria=["a"])
    parsed = [
        code_parser.ParsedFile(path=".github/workflows/evil.yml", content="x"),
        code_parser.ParsedFile(path="src/ok.py", content="ok = 1\n"),
    ]
    monkeypatch.setattr("src.orchestrator.parse_generated_code", lambda _code: parsed)
    state = {"blueprint": bp, "workspace_root": str(repo), "generated_code": "stub",
             "tool_calls_log": [], "trace": []}
    result = await apply_code_node(state)
    assert not (repo / ".github" / "workflows" / "evil.yml").exists()
    assert (repo / "src" / "ok.py").read_text() == "ok = 1\n"
    assert any("refused protected path" in t for t in result["trace"])


async def test_mcp_relative_symlink_into_git_blocked(tmp_path):
    (tmp_path / ".git" / "hooks").mkdir(parents=True)
    (tmp_path / "src").mkdir()
    (tmp_path / "src" / "hooks").symlink_to(tmp_path / ".git" / "hooks")
    with pytest.raises(BlockedPathError):
        await _mcp("write_file", str(tmp_path)).call_tool(
            "write_file", {"path": "src/hooks/pre-commit", "content": "x"})


async def test_mcp_unusual_path_key_still_checked():
    with pytest.raises(BlockedPathError):
        await _mcp("write_file").call_tool("write_file", {"file_path": ".git/hooks/x", "content": "x"})


async def test_mcp_write_tool_without_path_fails_closed():
    with pytest.raises(BlockedPathError, match="no path argument"):
        await _mcp("write_file").call_tool("write_file", {"content": "x"})


async def test_mcp_unknown_filesystem_tool_treated_as_write():
    # e.g. a future delete_file on the filesystem server
    with pytest.raises(BlockedPathError):
        await _mcp("delete_file").call_tool("delete_file", {"path": ".github/workflows/ci.yml"})


async def test_mcp_read_tool_without_path_allowed():
    """list_allowed_directories takes no path; it must not be blocked."""
    p = _mcp("list_allowed_directories")
    # Passes the policy checks and fails later only because no server is connected.
    with pytest.raises(Exception) as exc:
        await p.call_tool("list_allowed_directories", {})
    assert not isinstance(exc.value, BlockedPathError)
