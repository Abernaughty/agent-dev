"""Real (unmocked) MCP round-trip on the installed mcp SDK (issue #239).

Spawns a tiny stdio MCP server as a subprocess and talks to it through
MCPToolProvider, so SDK API changes (like mcp 2.x's snake_case fields)
fail here instead of only in production.
"""

import json
import sys
from pathlib import Path

import pytest

from src.tools.mcp_bridge import MCPConfig
from src.tools.mcp_provider import MCPToolProvider
from src.tools.provider import BlockedPathError

SERVER = Path(__file__).parent / "fixtures" / "mcp_echo_server.py"


@pytest.fixture
def config(tmp_path):
    cfg = tmp_path / "mcp-config.json"
    cfg.write_text(json.dumps({"servers": {"echo": {
        "package": "echo", "version": "0.0.1",
        "command": sys.executable, "args": [str(SERVER)], "env": {},
    }}}))
    return MCPConfig(cfg)


async def test_list_and_call_tools(config, tmp_path):
    async with MCPToolProvider(config, workspace_root=tmp_path) as provider:
        tools = {t.name: t for t in await provider.list_tools()}
        assert {"read_file", "fail_tool"} <= set(tools)
        assert tools["read_file"].parameters["properties"]["path"]["type"] == "string"
        assert await provider.call_tool("read_file", {"path": "src/a.py"}) == "content of src/a.py"


async def test_tool_error_is_reported_as_error(config, tmp_path):
    async with MCPToolProvider(config, workspace_root=tmp_path) as provider:
        out = await provider.call_tool("fail_tool", {"path": "x"})
        assert out.startswith("Error")


async def test_policy_still_applies_on_real_connection(config, tmp_path):
    async with MCPToolProvider(config, workspace_root=tmp_path) as provider:
        with pytest.raises(BlockedPathError):
            await provider.call_tool("read_file", {"path": ".git/config"})
