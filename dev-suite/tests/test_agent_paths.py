"""Tests for validating LLM-chosen file paths (issue #207)."""

import pytest
from pydantic import ValidationError

from src.agents.architect import Blueprint, SubTask
from src.agents.qa import FailureReport
from src.orchestrator import _build_retry_file_context, _written_paths, apply_code_node
from src.tools.paths import validate_agent_path

# -- validate_agent_path --

@pytest.mark.parametrize("raw,expected", [
    ("src/main.py", "src/main.py"),
    ("./src/main.py", "src/main.py"),
    ("src\\utils\\x.py", "src/utils/x.py"),
    ("  greet.py ", "greet.py"),
    ("dashboard/src/lib/a.svelte", "dashboard/src/lib/a.svelte"),
])
def test_valid_paths_are_normalised(raw, expected):
    assert validate_agent_path(raw) == expected


@pytest.mark.parametrize("bad", [
    "", "   ", ".",
    "/etc/passwd", "C:\\Windows\\x", "C:/x", "\\\\server\\share\\x",
    "../x.py", "src/../../x.py", "a/../b.py",
    ".git/hooks/pre-commit", "sub/.git/config", ".GIT/hooks/x",
    ".env", "dev-suite/.env", ".ENV", "Server.KEY", "config/server.key", "id_rsa",
    "bad\x00name.py",
])
def test_unsafe_paths_rejected(bad):
    with pytest.raises(ValueError):
        validate_agent_path(bad)


# -- Models --

def _bp(files):
    return Blueprint(task_id="t", target_files=files, instructions="i", constraints=[], acceptance_criteria=["a"])


def test_blueprint_rejects_unsafe_target_files():
    with pytest.raises(ValidationError):
        _bp(["src/ok.py", "../../.ssh/config"])
    with pytest.raises(ValidationError):
        _bp(["/etc/hosts"])


def test_blueprint_normalises_target_files():
    assert _bp(["./src/a.py"]).target_files == ["src/a.py"]


def test_subtask_rejects_unsafe_target_files():
    with pytest.raises(ValidationError):
        SubTask(sub_task_id="s", parent_task_id="p", sequence=1, target_files=[".env"],
                instructions="i", description="d")


def test_failure_report_drops_unsafe_files_but_keeps_verdict():
    r = FailureReport(task_id="t", status="fail", failed_files=["src/a.py", "/etc/passwd", "../x", ".env"])
    assert r.status == "fail"
    assert r.failed_files == ["src/a.py"]


# -- Retry context --

def test_retry_context_skips_blocked_and_escaping_files(tmp_path):
    ws = tmp_path / "ws"
    ws.mkdir()
    (ws / "a.py").write_text("print('a')\n")
    (ws / ".env").write_text("SECRET=1\n")
    (tmp_path / "outside.py").write_text("nope\n")
    report = FailureReport.model_construct(task_id="t", status="fail",
                                           failed_files=["a.py", ".env", "../outside.py"])
    ctx = _build_retry_file_context(report, _bp(["a.py"]), ws)
    assert "print('a')" in ctx
    assert "SECRET" not in ctx
    assert "nope" not in ctx


# -- Only files actually written are picked up --

def test_written_paths(tmp_path):
    log = [
        {"tool": "filesystem_write", "success": True, "path": "a.py"},
        {"tool": "filesystem_patch", "success": False, "path": "b.py"},
        {"tool": "filesystem_read", "success": True, "path": "c.py"},
        {"tool": "filesystem_write", "success": True, "path": "../escape.py"},
    ]
    assert _written_paths(log, tmp_path, tmp_path) == {(tmp_path / "a.py").resolve()}
    assert _written_paths([{"tool": "filesystem_write", "success": True}], tmp_path, tmp_path) is None
    # Every recorded path invalid -> unknown (None), not "nothing written" (empty set)
    only_bad = [{"tool": "filesystem_write", "success": True, "path": "/sandbox/greet.py"}]
    assert _written_paths(only_bad, tmp_path, tmp_path) is None


async def test_apply_code_only_includes_written_target_files(tmp_path):
    (tmp_path / ".git").mkdir()
    (tmp_path / "written.py").write_text("x = 1\n")
    (tmp_path / "untouched.py").write_text("y = 2\n")
    state = {
        "blueprint": _bp(["written.py", "untouched.py"]),
        "workspace_root": str(tmp_path),
        "generated_code": "",
        "tool_calls_log": [{"tool": "filesystem_write", "success": True, "agent": "developer", "path": "written.py"}],
        "trace": [],
    }
    result = await apply_code_node(state)
    assert [f["path"] for f in result["parsed_files"]] == ["written.py"]
