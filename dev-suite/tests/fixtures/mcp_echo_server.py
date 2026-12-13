"""Tiny stdio MCP server used by test_mcp_roundtrip.py (issue #239)."""

from mcp.server.mcpserver import MCPServer

server = MCPServer("echo")


@server.tool()
def read_file(path: str) -> str:
    """Pretend to read a file: echo the path back."""
    return f"content of {path}"


@server.tool()
def fail_tool(path: str) -> str:
    """Always raises, to exercise is_error results."""
    raise RuntimeError(f"cannot handle {path}")


if __name__ == "__main__":
    server.run()
