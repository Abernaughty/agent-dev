"""Secrets and git-ignored files never reach the sandbox (issue #209)."""

import shutil
import subprocess
from unittest.mock import MagicMock

import pytest

from src.sandbox.e2b_runner import _write_project_files
from src.sandbox.project_runner import _read_project_files
from src.tools.paths import sandbox_upload_violation


def _make_project(root):
    (root / "src").mkdir()
    (root / "src" / "app.py").write_text("x = 1\n")
    (root / ".env").write_text("ANTHROPIC_API_KEY=sk-real\n")
    (root / "dev-suite").mkdir()
    (root / "dev-suite" / ".env.local").write_text("GITHUB_TOKEN=ghp_real\n")
    (root / "certs").mkdir()
    (root / "certs" / "server.key").write_text("-----BEGIN PRIVATE KEY-----\n")


def test_secrets_not_read_without_git(tmp_path):
    _make_project(tmp_path)
    files = _read_project_files(tmp_path)
    assert "src/app.py" in files
    assert ".env" not in files
    assert "dev-suite/.env.local" not in files
    assert "certs/server.key" not in files
    assert not any("sk-real" in c or "ghp_real" in c for c in files.values())


@pytest.mark.skipif(shutil.which("git") is None, reason="git not installed")
def test_gitignore_respected_and_secrets_still_blocked(tmp_path):
    _make_project(tmp_path)
    subprocess.run(["git", "init", "-q", str(tmp_path)], check=True)
    (tmp_path / ".gitignore").write_text("out/\n*.log\n")
    (tmp_path / "out").mkdir()
    (tmp_path / "out" / "generated.py").write_text("gen = 1\n")
    (tmp_path / "debug.log").write_text("log\n")
    (tmp_path / "new_untracked.py").write_text("n = 1\n")  # untracked, not ignored

    files = _read_project_files(tmp_path)
    assert "src/app.py" in files
    assert "new_untracked.py" in files
    assert ".gitignore" in files
    assert "out/generated.py" not in files
    assert "debug.log" not in files
    # .env is not in .gitignore here, but the blocklist still keeps it out
    assert ".env" not in files


@pytest.mark.parametrize("path,ok", [
    ("src/app.py", True),
    (".env", False),
    ("a/b/.env.production", False),
    ("keys/id_rsa", False),
    (".git/config", False),
    ("/etc/passwd", False),
    ("../x.py", False),
    ("", False),
    ("src/a\x00b.py", False),
])
def test_sandbox_upload_violation(path, ok):
    assert (sandbox_upload_violation(path) is None) is ok


def test_write_project_files_guard_and_quoting():
    sbx = MagicMock()
    _write_project_files(sbx, {
        "src/app.py": "x",
        ".env": "SECRET",
        ".git/hooks/pre-commit": "evil",
        "it's dir/f.py": "y",
        "win\\style\\g.py": "z",
    })
    written = [c.args[0] for c in sbx.files.write.call_args_list]
    assert written == ["src/app.py", "it's dir/f.py", "win/style/g.py"]
    mkdirs = [c.args[0] for c in sbx.commands.run.call_args_list]
    assert "mkdir -p src" in mkdirs
    assert "mkdir -p 'it'\"'\"'s dir'" in mkdirs
